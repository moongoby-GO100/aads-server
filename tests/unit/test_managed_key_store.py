"""가짜 키만으로 관리 API의 권한, 비노출, 상태 전이와 원자성을 검증한다."""
from __future__ import annotations

import ast
import copy
import json
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest
import structlog
from fastapi import FastAPI

from app.api import admin_managed_keys as api
from app.services import managed_key_store as store
from tests.unit.test_server_secret_store import FakeSecretDB

BASE = "/api/v1/admin/managed-keys"
PASSWORD = "only-for-tests!42"
VALUE = "sk-ant-api03-" + "F" * 40
CIPHER = "not-a-real-ciphertext"
COMMON = dict(alias="demo-key", display_name="테스트 키", owner_label="관리자", purpose="시험", password=PASSWORD)
EXTERNAL = dict(COMMON, provider="anthropic", value=VALUE)
INTERNAL = dict(COMMON, key_type="hmac_signing_256")
REFERENCE = dict(COMMON, reference_label="보안 금고")


class ManagedDB(FakeSecretDB):
    def __init__(self):
        super().__init__()
        self.keys = {}
        self.versions = {}
        self.history = []
        self.failure = None
        self.generated = []

    @asynccontextmanager
    async def transaction(self):
        before = copy.deepcopy((self.keys, self.versions, self.history))
        try:
            async with super().transaction():
                yield
                if self.failure == "commit" and len(self.history) > len(before[2]):
                    raise RuntimeError(VALUE + PASSWORD)
        except BaseException:
            self.keys, self.versions, self.history = before
            raise

    @staticmethod
    def public(row):
        result = dict(row)
        result.pop("provider")
        expired = row["expires_at"] is not None and row["expires_at"] <= datetime.now(timezone.utc)
        result["effective_status"] = "expired" if expired and row["status"] == "active" else row["status"]
        return result

    async def fetch(self, sql, *args):
        assert "encrypted_value" not in sql and "managed_key_versions" not in sql and "*" not in sql
        if self.failure == "missing":
            raise RuntimeError(VALUE)
        return [self.public(row) for (tenant, _), row in self.keys.items() if tenant == args[0]]

    async def fetchrow(self, sql, *args):
        assert "encrypted_value" not in sql and "managed_key_versions" not in sql and "*" not in sql
        tenant, key_id = args[:2]
        if "INSERT INTO managed_keys" in sql:
            alias = args[1]
            if any(t == tenant and key["alias"] == alias for (t, _), key in self.keys.items()):
                return None
            key_id = uuid4()
            row = dict(id=key_id, alias=alias, kind=args[3], provider=args[4], purpose=args[5],
                       owner_label=args[6], current_version=args[9], expires_at=args[10], status="disabled",
                       revision=1, created_at=datetime.now(timezone.utc))
            self.keys[tenant, key_id] = row
            return self.public(row)
        row = self.keys.get((tenant, key_id))
        if not row:
            return None
        if "FOR UPDATE" in sql:
            return dict(row, expired=bool(row["expires_at"] and row["expires_at"] <= datetime.now(timezone.utc)))
        if "UPDATE managed_keys" in sql:
            row.update(status=args[2], current_version=args[3], expires_at=args[4], revision=row["revision"] + 1)
        return self.public(row)

    async def execute(self, sql, *args):
        if "server_runtime_secret_audit_logs" in sql:
            return await super().execute(sql, *args)
        if "managed_key_audit_logs" in sql:
            if args[4] == "success":
                assert self.tx_depth == 1
                if self.failure == "audit":
                    raise RuntimeError(VALUE + PASSWORD)
            else:
                assert self.tx_depth == 0
            self.history.append(args)
            return "INSERT 0 1"
        assert self.tx_depth == 1
        if "INSERT INTO managed_key_versions" in sql:
            self.versions[args[:3]] = ("current", args[3])
            return "INSERT 0 1"
        if "SET state = 'retired'" in sql:
            self.versions[args[:3]] = ("retired", self.versions[args[:3]][1])
            return "UPDATE 1"
        if "SET state = 'destroyed'" in sql:
            assert "encrypted_value = NULL" in sql
            for index in self.versions:
                if index[:2] == args[:2]:
                    self.versions[index] = ("destroyed", None)
            return "UPDATE 2"
        raise AssertionError(sql)


@pytest.fixture
async def client_db(monkeypatch):
    db = ManagedDB()
    user = dict(auth_type="human_session", is_internal_admin=True, user_id="admin-test",
                email="fake@example.invalid", tenant_id=str(uuid4()))

    async def current():
        return user

    async def verify(email, password):
        return password == PASSWORD and email == user["email"]

    def encrypt(value):
        db.generated.append(value)
        if db.failure == "encrypt":
            raise RuntimeError(value + PASSWORD)
        return value if db.failure == "plaintext" else CIPHER

    api.reauth.reset_reauth_rate_limit()
    monkeypatch.setattr(api, "get_pool", lambda: db)
    monkeypatch.setattr(api.reauth, "_verify_own_password", verify)
    monkeypatch.setattr(store.credential_vault, "encrypt_value", encrypt)
    app = FastAPI(debug=True)
    app.include_router(api.router, prefix="/api/v1")
    app.dependency_overrides[api.get_current_user] = current
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        yield client, db, user
    api.reauth.reset_reauth_rate_limit()


def safe(db, *responses):
    output = repr((db.audits, db.history)) + "".join(r.text for r in responses)
    for sensitive in (VALUE, PASSWORD, CIPHER, *db.generated):
        assert sensitive not in output


@pytest.mark.parametrize("change", [
    {"is_internal_admin": False}, {"auth_type": "service"}, {"auth_type": None}, {"tenant_id": None},
])
async def test_reject_before_body(client_db, change):
    client, db, user = client_db
    user.update(change)
    for result in (await client.get(BASE), await client.get(BASE + "/" + str(uuid4())),
                   await client.post(BASE + "/external", content=VALUE)):
        assert result.status_code == 403
        safe(db, result)
    assert not db.keys and not db.generated


async def test_tenant_scope_and_conflict(client_db):
    client, db, user = client_db
    created = await client.post(BASE + "/external", json=EXTERNAL)
    assert created.status_code == 201
    url = BASE + "/" + created.json()["key"]["id"]
    duplicate = await client.post(BASE + "/external", json=EXTERNAL)
    assert duplicate.status_code == 409 and duplicate.json()["detail"]["code"] == "alias_conflict"
    user["tenant_id"] = str(uuid4())
    assert (await client.get(BASE)).json() == {"keys": []}
    assert (await client.get(url)).status_code == 404
    assert (await client.post(url + "/enable", json=dict(password=PASSWORD, expected_revision=1))).status_code == 404
    assert (await client.post(BASE + "/external", json=EXTERNAL)).status_code == 201
    assert (await client.post(BASE + "/external", json=dict(EXTERNAL, tenant_id=str(uuid4())))).status_code == 422
    assert len(db.keys) == 2


async def test_password_first_and_shared_db(client_db, monkeypatch):
    client, db, user = client_db
    monkeypatch.setenv("SERVER_SECRET_REAUTH_MAX_ATTEMPTS", "2")
    for fields in (dict(value="bad"), dict(alias="!")):
        api.reauth.reset_reauth_rate_limit()
        result = await client.post(BASE + "/external", json=dict(EXTERNAL, password="wrong", **fields))
        assert result.status_code == 403 and result.json()["detail"]["code"] == "invalid_password"
    api.reauth.reset_reauth_rate_limit()
    blocked = await client.post(BASE + "/external", json=EXTERNAL)
    assert blocked.status_code == 429 and not db.keys and not db.generated
    safe(db, result, blocked)


@pytest.mark.parametrize("content,media", [
    (json.dumps(VALUE), "application/json"), (json.dumps([VALUE]), "application/json"),
    (json.dumps(EXTERNAL), "text/plain"), ('{"value":"' + VALUE, "application/json"),
    (json.dumps(dict(EXTERNAL, extra=PASSWORD)), "application/json"),
    (json.dumps(dict(EXTERNAL, value={"inner": VALUE})), "application/json"),
    ('{"value":"' + VALUE + '","value":"' + PASSWORD + '"}', "application/json"),
    (json.dumps(EXTERNAL) + " " * 16384, "application/json"),
])
async def test_bad_body(client_db, content, media, caplog):
    client, db, _ = client_db
    with structlog.testing.capture_logs() as logs:
        r = await client.post(BASE + "/external", content=content, headers={"content-type": media})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "invalid_request"
    assert db.history[-1][4:6] == ("rejected", "invalid_request")
    assert not db.keys and not db.generated
    safe(db, r)
    assert all(x not in repr(logs) + caplog.text for x in (VALUE, PASSWORD))


@pytest.mark.parametrize("value", [
    "sk-ant-oat01-" + "z" * 40, "sk-ant-admin01-" + "x" * 40, "sk-admin-" + "a" * 40,
    "x" * 4097, "a" * 20 + " ", "x" * 28 + "\x00", "x" * 20 + "\n", "short",
])
async def test_invalid_external(client_db, value):
    client, db, _ = client_db
    r = await client.post(BASE + "/external", json=dict(EXTERNAL, provider="generic", value=value))
    assert r.status_code == 422 and r.json()["detail"]["code"] == "invalid_key_value"
    assert not db.generated and not db.keys


@pytest.mark.parametrize("field", ["display_name", "purpose", "usage_note", "owner_label", "reference_label"])
async def test_reject_secret_in_notes(client_db, field):
    client, db, _ = client_db
    for token in (VALUE, "A" * 45, PASSWORD):
        r = await client.post(BASE + "/reference", json=dict(REFERENCE, **{field: "메모 " + token}))
        assert r.status_code == 422 and not db.keys
        safe(db, r)


@pytest.mark.parametrize("failure", ["audit", "commit", "encrypt", "plaintext"])
async def test_atomic_failures(client_db, failure, caplog):
    client, db, _ = client_db
    db.failure = failure
    with structlog.testing.capture_logs() as logs:
        result = await client.post(BASE + "/external", json=EXTERNAL)
    assert result.status_code == 503 and result.json()["detail"]["code"] == "managed_key_store_unavailable"
    assert not db.keys and not db.versions
    assert [row[4] for row in db.history] == ["rejected"]
    safe(db, result)
    assert all(x not in repr(logs) + caplog.text for x in (VALUE, PASSWORD, CIPHER))


async def test_lifecycle(client_db):
    client, db, user = client_db
    created = await client.post(BASE + "/external", json=EXTERNAL)
    key = created.json()["key"]
    assert key["status"] == "disabled" and key["revision"] == key["current_version"] == 1
    index = UUID(user["tenant_id"]), UUID(key["id"])
    url = BASE + "/" + key["id"]

    async def change(action, revision, expected=200, **params):
        payload = dict(password=PASSWORD, expected_revision=revision, **params)
        r = await client.post(url + "/" + action, json=payload)
        safe(db, r)
        assert r.status_code == expected
        return r.json()

    for action in ("replace", "disable", "enable", "expiry"):
        assert (await client.post(url + "/" + action, json=dict(password=PASSWORD))).status_code == 422
    assert (await change("enable", 1))["key"]["status"] == "active"
    assert (await change("replace", 1, 409, value=VALUE))["detail"]["code"] == "revision_conflict"
    assert (await change("replace", 2, value=VALUE + "x"))["key"]["current_version"] == 2
    assert list(db.versions.values()) == [("retired", CIPHER), ("current", CIPHER)]
    now = datetime.now(timezone.utc)
    await change("expiry", 3, 422, expires_at=now.isoformat())
    await change("expiry", 3, expires_at=(now + timedelta(days=1)).isoformat())
    db.keys[index]["expires_at"] = now
    detail, listing = await client.get(url), await client.get(BASE)
    assert detail.json()["key"]["effective_status"] == "expired"
    assert listing.json()["keys"] == [detail.json()["key"]]
    assert (await change("disable", 4))["key"]["status"] == "disabled"
    assert (await change("enable", 5, 409))["detail"]["code"] == "key_expired"
    await change("expiry", 5, expires_at=(now + timedelta(days=2)).isoformat())
    await change("enable", 6)
    await change("revoke", 7, 422, confirm_alias="bad")
    revoked = await change("revoke", 7, confirm_alias=key["alias"], reason="leaked")
    assert revoked["issuer_revocation_required"] and revoked["key"]["status"] == "revoked"
    assert list(db.versions.values()) == [("destroyed", None)] * 2
    for action in ("enable", "disable", "replace", "expiry", "revoke"):
        assert (await change(action, 8, 409))["detail"]["code"] == "key_revoked"
    safe(db, created, detail, listing)


@pytest.mark.parametrize("action,body", [("internal", INTERNAL), ("reference", REFERENCE)])
async def test_no_user_value_or_generated_value_returned(client_db, action, body):
    client, db, _ = client_db
    url = BASE + "/" + action
    assert (await client.post(url, json=dict(body, value=VALUE))).status_code == 422
    if action == "internal":
        assert (await client.post(url, json=dict(body, key_type="unlisted"))).status_code == 422
    created = await client.post(url, json=body)
    assert created.status_code == 201
    key = created.json()["key"]
    url = BASE + "/" + key["id"]
    payload = dict(expected_revision=1, password=PASSWORD)
    assert (await client.post(url + "/replace", json=dict(payload, value=VALUE))).status_code == 422
    replaced = await client.post(url + "/replace", json=payload)
    if action == "internal":
        assert replaced.status_code == 200 and len(set(db.generated)) == 2
        assert all(len(value) == 43 for value in db.generated)
    else:
        assert replaced.status_code == 422 and key["current_version"] is None
        assert not db.versions and not db.generated
    revoked = await client.post(url + "/revoke", json=dict(password=PASSWORD, confirm_alias=body["alias"]))
    assert revoked.status_code == 200 and "issuer_revocation_required" not in revoked.json()
    safe(db, created, replaced, revoked)


async def test_missing_table_is_sanitized(client_db):
    client, db, _ = client_db
    db.failure = "missing"
    result = await client.get(BASE)
    assert result.status_code == 503 and result.json()["detail"]["code"] == "managed_key_store_unavailable"
    safe(db, result)


def test_storage_only_and_migration_gate():
    from scripts.check_migration_txn import check_migration_file

    for module in (api, store):
        source = Path(module.__file__).read_text()
        assert "decrypt_value" not in source and "resolve_runtime_secret_bytes" not in source
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                names = [node.module] if isinstance(node, ast.ImportFrom) else [x.name for x in node.names]
                assert all(name.split(".")[0] not in {
                    "httpx", "requests", "urllib", "socket", "aiohttp", "http", "anthropic", "openai",
                } for name in names)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                assert node.func.attr not in {"connect", "create_connection", "urlopen", "open_connection"}
    migration = Path(__file__).resolve().parents[2] / "migrations/20261231_managed_keys.sql"
    result = check_migration_file(migration)
    assert not result.errors and not result.warnings


async def test_no_value_embedded_in_alias(client_db):
    client, db, _ = client_db
    value = "only-a-test-value"
    body = dict(EXTERNAL, alias="copy-" + value, value=value, provider="generic")
    result = await client.post(BASE + "/external", json=body)
    assert result.status_code == 422 and not db.keys
    assert value not in result.text + repr(db.history)


@pytest.mark.parametrize("failure", ["audit", "commit", "encrypt", "plaintext"])
async def test_change_failure_keeps_version_and_revision(client_db, failure):
    client, db, _ = client_db
    created = await client.post(BASE + "/external", json=EXTERNAL)
    url = BASE + "/" + created.json()["key"]["id"]
    before = copy.deepcopy((db.keys, db.versions))
    db.failure = failure
    operations = [("replace", dict(value=VALUE + "a"))]
    if failure in ("audit", "commit"):
        operations.append(("revoke", dict(confirm_alias=EXTERNAL["alias"])))
    for action, fields in operations:
        body = dict(password=PASSWORD, expected_revision=1, **fields)
        result = await client.post(url + "/" + action, json=body)
        assert result.status_code == 503 and (db.keys, db.versions) == before
        assert db.history[-1][4] == "rejected"
        safe(db, result)


@pytest.mark.parametrize("provider,value", [
    ("anthropic", "sk-" + "x" * 40),
    ("openai", "sk-ant-api03-" + "x" * 40),
    ("gemini", "sk-" + "x" * 40),
    ("deepseek", "sk-" + "z" * 20),
])
async def test_provider_format(client_db, provider, value):
    client, db, _ = client_db
    result = await client.post(BASE + "/external", json=dict(EXTERNAL, provider=provider, value=value))
    assert result.json()["detail"]["code"] == "invalid_key_value"
    assert not db.keys and not db.generated
