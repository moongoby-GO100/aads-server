"""관리 API와 구독별 서명 시험. 시험용 키와 메모리 DB만 사용한다."""
import base64
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
import pywebpush
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, utils
from fastapi import FastAPI, HTTPException

from app.api import admin_web_push_keys as api
from app.services import push_notifications as push
from app.services import web_push_key_store as store
from app.services import web_push_keys as keys
from tests.unit.test_server_secret_store import FakeSecretDB
from tests.unit.test_web_push_key_versions import Db, ENDPOINT, USER, save, send

BASE = "/api/v1/admin/web-push-keys"
PASSWORD = "test-password-only"
BODY = {"password": PASSWORD, "expected_revision": 1}


class KeyDb(Db):
    def __init__(self):
        super().__init__()
        self.migrate()
        self.auth = FakeSecretDB()
        self.failure = None
        self.sql.executescript("""
            CREATE TABLE web_push_key_state(singleton BOOLEAN, revision INT);
            INSERT INTO web_push_key_state VALUES (TRUE, 1);
            CREATE TABLE web_push_vapid_keys(
                key_id TEXT PRIMARY KEY, public_key TEXT, source TEXT, status TEXT,
                is_leaked BOOLEAN DEFAULT FALSE, encrypted_private_key TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP, activated_at TEXT, created_by TEXT);
            CREATE TABLE web_push_key_audit_logs(
                tenant_id TEXT, actor_user_id TEXT, client_ip TEXT, action TEXT,
                key_id TEXT, outcome TEXT, reason TEXT);
        """)

    @asynccontextmanager
    async def transaction(self, *, isolation=None, readonly=False):
        if readonly:
            assert isolation == "repeatable_read"
        async with super().transaction():
            yield
            if self.failure == "commit" and not readonly:
                self.failure = None
                raise RuntimeError(PASSWORD)

    def query(self, sql, *args):
        return super().query(sql.replace("FOR UPDATE", ""), *args)

    async def fetchval(self, sql, *args):
        if "server_runtime" in sql or "advisory" in sql:
            return await self.auth.fetchval(sql, *args)
        if "information_schema" in sql:
            return await super().fetchval(sql)
        return self.query(sql, *args).fetchone()[0]

    async def fetch(self, sql, *args):
        return list(self.query(sql, *args))

    async def execute(self, sql, *args):
        if "server_runtime" in sql:
            return await self.auth.execute(sql, *args)
        if "INSERT INTO web_push_key_audit_logs" in sql:
            if self.failure == "audit":
                raise RuntimeError(PASSWORD)
            self.query(sql, *args)
            return "INSERT 0 1"
        if self.failure == "transition" and "UPDATE web_push_vapid_keys" in sql and "status = 'current'" in sql:
            raise RuntimeError(PASSWORD)
        return await super().execute(sql, *args)

    def snapshot(self):
        return [list(self.sql.execute("SELECT * FROM " + table))
                for table in ("web_push_key_state", "web_push_vapid_keys", "app_push_subscriptions")]

    def audits(self):
        return [dict(row) for row in self.sql.execute("SELECT * FROM web_push_key_audit_logs")]


def encode(data):
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def make_pair():
    key = ec.generate_private_key(ec.SECP256R1())
    public = key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    return encode(public), encode(key.private_numbers().private_value.to_bytes(32, "big"))


@pytest.fixture
async def setup(monkeypatch):
    db = KeyDb()
    user = dict(USER, auth_type="human_session", is_internal_admin=True, email="admin@example.invalid")
    public, private = make_pair()
    monkeypatch.setattr(keys, "environment_keys", lambda: keys.EnvironmentKeys(
        public, private, keys.key_id_for_public_key(public)))
    monkeypatch.setattr(store.credential_vault, "_VAULT_KEY", Fernet.generate_key())
    monkeypatch.setattr(store.credential_vault, "_VAULT_PREVIOUS_KEYS", ())
    for module in (api, keys, push):
        monkeypatch.setattr(module, "get_pool", lambda: db)
    monkeypatch.setattr(push, "_schema_ready", True)
    monkeypatch.setattr(push, "_key_column_cache", None)
    api.reauth.reset_reauth_rate_limit()

    async def verify(email, password):
        return email == user["email"] and password == PASSWORD

    async def current():
        return user

    monkeypatch.setattr(api.reauth, "_verify_own_password", verify)
    app = FastAPI()
    app.include_router(api.router, prefix="/api/v1")
    app.dependency_overrides[api.get_current_user] = current
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        yield SimpleNamespace(client=client, db=db, user=user, public=public, private=private,
                              key_id=keys.key_id_for_public_key(public))
    api.reauth.reset_reauth_rate_limit()
    db.sql.close()


async def post(setup, path, revision, status=200, **fields):
    response = await setup.client.post(BASE + "/" + path, json=dict(BODY, expected_revision=revision, **fields))
    assert response.status_code == status, response.text
    assert PASSWORD not in response.text and setup.private not in response.text
    return response.json()


async def candidate(setup, revision=1):
    result = await post(setup, "candidates", revision, 201)
    assert result["revision"] == revision + 1
    return result["key"]


async def test_auth_and_rejections(setup, monkeypatch):
    before = setup.db.snapshot()
    setup.user["is_internal_admin"] = False
    assert (await setup.client.get(BASE)).status_code == 403
    await post(setup, "candidates", 1, 403)
    setup.user["is_internal_admin"] = True
    monkeypatch.setattr(api.reauth, "_reauth_max_attempts", lambda: 1)
    await post(setup, "candidates", 1, 403, password="wrong")
    await post(setup, "candidates", 1, 429)
    assert setup.db.snapshot() == before
    assert [a["reason"] for a in setup.db.audits()] == [
        "human_admin_session_required", "invalid_password", "too_many_attempts"]


@pytest.mark.parametrize("body", [
    {}, {"password": PASSWORD}, {"expected_revision": 1}, dict(BODY, password=" "),
    dict(BODY, expected_revision=True), dict(BODY, expected_revision=0),
    dict(BODY, expected_revision=1.0), dict(BODY, expected_revision="1"),
    dict(BODY, key=PASSWORD), '{"password":"a","password":"b","expected_revision":1}',
    pytest.param("a" * 16385, id="oversize"),
])
async def test_invalid_input(setup, body):
    before = setup.db.snapshot()
    response = await setup.client.post(BASE + "/candidates", content=body if isinstance(body, str) else json.dumps(body),
                                       headers={"Content-Type": "application/json"})
    assert response.status_code == 422 and response.json()["detail"]["code"] == "invalid_request"
    assert setup.db.snapshot() == before and len(setup.db.audits()) == 1
    assert PASSWORD not in response.text + repr(setup.db.audits())


@pytest.mark.parametrize("failure", ["commit", "audit", "encrypt", "plaintext"])
async def test_write_failure_is_atomic(setup, failure, monkeypatch, caplog):
    before = setup.db.snapshot()
    setup.db.failure = failure

    def encrypt(value):
        if failure == "plaintext":
            return value
        raise RuntimeError(PASSWORD + value)

    if failure in ("encrypt", "plaintext"):
        monkeypatch.setattr(store.credential_vault, "encrypt_value", encrypt)
    result = await post(setup, "candidates", 1, 503)
    assert result["detail"]["code"] == "web_push_key_store_unavailable"
    assert setup.db.snapshot() == before
    assert not any(a["outcome"] == "success" for a in setup.db.audits())
    assert len(setup.db.audits()) == (0 if failure == "audit" else 1)
    assert PASSWORD not in caplog.text + repr(setup.db.audits())


async def test_counts_and_revision(setup):
    key = await candidate(setup)
    assert (await post(setup, "candidates", 2, 409))["detail"]["code"] == "candidate_exists"
    assert (await post(setup, "candidates", 1, 409))["detail"]["code"] == "revision_conflict"
    assert len(setup.db.audits()) == 3
    for tenant, enabled, key_id in [(str(uuid4()), True, key["key_id"]), (USER["tenant_id"], True, key["key_id"]),
                                    (str(uuid4()), False, key["key_id"]), (str(uuid4()), True, None)]:
        setup.db.sql.execute("INSERT INTO app_push_subscriptions(tenant_id, enabled, vapid_key_id) VALUES(?,?,?)",
                             (tenant, enabled, key_id))
    response = await setup.client.get(BASE)
    result = response.json()
    assert result["revision"] == 2 and result["current_key_id"] == setup.key_id
    assert result["unknown_null_count"] == 1
    items = {item["key_id"]: item for item in result["keys"]}
    managed = items[key["key_id"]]
    assert managed["active_subscription_count"] == 2 and managed["can_activate"]
    assert not managed["can_destroy"]
    assert set(managed["destroy_blockers"]) == {"unknown_subscriptions", "active_subscriptions"}
    assert set(items[setup.key_id]["destroy_blockers"]) == {"is_current", "unknown_subscriptions", "environment_key"}
    cipher = setup.db.sql.execute("SELECT encrypted_private_key FROM web_push_vapid_keys").fetchone()[0]
    private = store.credential_vault.decrypt_value(cipher)
    assert len(base64.urlsafe_b64decode(private + "=")) == 32
    for value in (cipher, private, PASSWORD, setup.private):
        assert value not in response.text + repr(setup.db.audits()) + repr(await keys.list_signers())


async def test_switch_and_rollback_sign_with_subscription_key(setup, monkeypatch):
    signatures = []

    class FakePusher:
        def __init__(self, subscription_info, **kwargs):
            self.endpoint = subscription_info["endpoint"]

        def send(self, data, headers, **kwargs):
            signatures.append((self.endpoint, headers["Authorization"]))
            return SimpleNamespace(status_code=201)

    monkeypatch.setattr(pywebpush, "WebPusher", FakePusher)
    await save(setup.public, "/old")
    key = await candidate(setup)
    await post(setup, key["key_id"] + "/activate", 2)
    await save(key["public_key"], "/new")
    for current in (key["key_id"], setup.key_id):
        assert (await keys.current_signer()).key_id == current
        assert await send() == {"sent": 2, "failed": 0}
        assert len(signatures) == 2
        for endpoint, header in signatures:
            public = setup.public if endpoint == ENDPOINT + "/old" else key["public_key"]
            token = header.split("t=")[1].split(",")[0]
            message, signature = token.rsplit(".", 1)
            raw = base64.urlsafe_b64decode(signature + "==")
            der = utils.encode_dss_signature(int.from_bytes(raw[:32]), int.from_bytes(raw[32:]))
            verifier = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), base64.urlsafe_b64decode(public + "="))
            verifier.verify(der, message.encode(), ec.ECDSA(hashes.SHA256()))
        signatures.clear()
        if current == key["key_id"]:
            await post(setup, setup.key_id + "/activate", 3)


async def test_leak_replacement_is_atomic(setup):
    await save(setup.public)
    first = await candidate(setup)
    target = setup.key_id + "/mark-leaked"
    for body, code in [({"confirm_affected_count": 0}, "count_changed"),
                       ({"confirm_affected_count": 1}, "replacement_required")]:
        result = await post(setup, target, 2, 409, **body)
        assert result["detail"]["code"] == code
        if code == "count_changed":
            assert result["detail"]["current_count"] == 1
    await post(setup, first["key_id"] + "/mark-leaked", 2, confirm_affected_count=0)
    args = dict(confirm_affected_count=1, activate_key_id=first["key_id"])
    assert (await post(setup, target, 3, 409, **args))["detail"]["code"] == "key_leaked"
    second = await candidate(setup, 3)
    args["activate_key_id"] = second["key_id"]
    before = setup.db.snapshot()
    setup.db.failure = "transition"
    await post(setup, target, 4, 503, **args)
    assert setup.db.snapshot() == before
    setup.db.failure = None
    await post(setup, target, 4, **args)
    assert [s.key_id for s in await keys.list_signers()] == [second["key_id"]]
    assert setup.db.row()["enabled"]
    with pytest.raises(HTTPException) as exc:
        await save(setup.public, "/new")
    assert exc.value.status_code == 409
    assert (await post(setup, target, 5, 409, confirm_affected_count=1))["detail"]["code"] == "already_leaked"


async def test_invalid_transitions_have_only_rejection_audits(setup, caplog):
    key = await candidate(setup)
    target = key["key_id"]
    before = setup.db.snapshot()
    for path, status, code, fields in [
        (setup.key_id + "/activate", 409, "already_current", {}),
        ("0" * 16 + "/activate", 404, "key_not_found", {}),
        (target + "/mark-leaked", 422, "invalid_request", {}),
        (target + "/mark-leaked", 422, "invalid_request", {"confirm_affected_count": False}),
        (target + "/mark-leaked", 422, "invalid_request",
         {"confirm_affected_count": 0, "activate_key_id": setup.key_id}),
    ]:
        result = await post(setup, path, 2, status, **fields)
        assert result["detail"]["code"] == code
        assert setup.db.snapshot() == before
    assert len(setup.db.audits()) == 6
    assert PASSWORD not in caplog.text + repr(setup.db.audits())


async def test_unavailable_managed_key_cannot_be_activated(setup, caplog):
    key = await candidate(setup)
    cipher = "invalid-test-ciphertext"
    setup.db.sql.execute("UPDATE web_push_vapid_keys SET encrypted_private_key=?", (cipher,))
    before = setup.db.snapshot()
    result = await post(setup, key["key_id"] + "/activate", 2, 409)
    assert result["detail"]["code"] == "key_unavailable"
    assert setup.db.snapshot() == before
    assert cipher not in caplog.text + repr(setup.db.audits()) + repr(result)


async def test_unrecorded_environment_legacy_can_be_marked_leaked(setup, monkeypatch):
    key = await candidate(setup)
    await post(setup, key["key_id"] + "/activate", 2)
    public, private = make_pair()
    new_id = keys.key_id_for_public_key(public)
    monkeypatch.setattr(keys, "environment_keys", lambda: keys.EnvironmentKeys(public, private, new_id))
    assert (await keys.signer_by_id(new_id)).status == "legacy"
    await post(setup, new_id + "/mark-leaked", 3, confirm_affected_count=0)
    assert await keys.signer_by_id(new_id) is None
    stored = setup.db.sql.execute(
        "SELECT source, encrypted_private_key, is_leaked FROM web_push_vapid_keys WHERE key_id=?", (new_id,)
    ).fetchone()
    assert tuple(stored) == ("environment", None, 1)


@pytest.mark.parametrize("changed", [False, True])
async def test_missing_environment_cannot_rollback(setup, monkeypatch, changed):
    key = await candidate(setup)
    await post(setup, key["key_id"] + "/activate", 2)
    replacement = keys.EnvironmentKeys()
    if changed:
        public, private = make_pair()
        replacement = keys.EnvironmentKeys(public, private, keys.key_id_for_public_key(public))
    monkeypatch.setattr(keys, "environment_keys", lambda: replacement)
    assert await keys.signer_by_id(setup.key_id) is None
    listing = (await setup.client.get(BASE)).json()
    assert not next(item for item in listing["keys"] if item["key_id"] == setup.key_id)["can_rollback"]
    assert (await post(setup, setup.key_id + "/activate", 3, 409))["detail"]["code"] == "key_unavailable"


@pytest.mark.parametrize("missing", ["web_push_vapid_keys", "web_push_key_state", "app_push_subscriptions",
                                     "web_push_key_audit_logs", "vapid_key_id"])
async def test_missing_schema(setup, missing):
    if missing == "vapid_key_id":
        setup.db.sql.execute("ALTER TABLE app_push_subscriptions DROP COLUMN vapid_key_id")
    else:
        setup.db.sql.execute("DROP TABLE " + missing)
    assert (await setup.client.get(BASE)).status_code == 503
    assert (await post(setup, "candidates", 1, 503))["detail"]["code"] == "web_push_key_store_unavailable"
