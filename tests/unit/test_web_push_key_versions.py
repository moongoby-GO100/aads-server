"""VAPID 구독별 서명 시험. 키, 발송기, DB 모두 로컬 시험용이다."""
from __future__ import annotations

import base64
import hashlib
import sqlite3
import sys
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import asyncpg
import pytest
from fastapi import HTTPException

from app.api import notifications as api
from app.services import obys_notifications as obys
from app.services import push_notifications as push
from app.services import web_push_keys as keys

USER = {"user_id": "user", "tenant_id": "00000000-0000-0000-0000-000000000001"}
ENDPOINT = "https://push.invalid/private-endpoint"
SECRET = "fake-private-value"
PUBLIC_A, PUBLIC_B, UNKNOWN = [
    base64.urlsafe_b64encode(b"\x04" + byte * 64).decode().rstrip("=")
    for byte in (b"A", b"B", b"C")
]
ID_A, ID_B = [
    hashlib.sha256(b"\x04" + byte * 64).hexdigest()[:16] for byte in (b"A", b"B")
]


class Db:
    def __init__(self):
        self.sql = sqlite3.connect(":memory:", isolation_level=None)
        self.sql.row_factory = sqlite3.Row
        self.sql.create_function("NOW", 0, lambda: "2026-12-31T00:00:00+00:00")
        self.sql.execute("""
            CREATE TABLE app_push_subscriptions (
                id TEXT PRIMARY KEY, tenant_id TEXT, user_id TEXT, endpoint TEXT,
                subscription TEXT, user_agent TEXT, enabled BOOLEAN, updated_at TEXT,
                last_success_at TEXT, last_error TEXT, last_error_at TEXT,
                UNIQUE (tenant_id, user_id, endpoint)
            )
        """)
        self.busy = False
        self.probes = 0
        self.fail_disable = False
        self.fail_upsert = False
        self.fail_lock = False
        self.operations = []
        self.key_rows = None

    @asynccontextmanager
    async def transaction(self):
        self.sql.execute("BEGIN")
        self.operations.append("BEGIN")
        try:
            yield self
        except Exception:
            self.sql.execute("ROLLBACK")
            raise
        else:
            self.sql.execute("COMMIT")

    def migrate(self):
        self.sql.execute("ALTER TABLE app_push_subscriptions ADD COLUMN vapid_key_id TEXT")

    @asynccontextmanager
    async def acquire(self):
        assert not self.busy
        self.busy = True
        try:
            yield self
        finally:
            self.busy = False

    def query(self, sql, *args):
        assert self.busy
        sql = sql.replace("::jsonb", "").replace("::text", "")
        bindings = {str(i): str(v) if isinstance(v, UUID) else v for i, v in enumerate(args, 1)}
        return self.sql.execute(sql, bindings)

    async def fetchval(self, sql):
        assert self.busy and "information_schema.columns" in sql and "vapid_key_id" in sql
        self.probes += 1
        return any(row["name"] == "vapid_key_id" for row in self.sql.execute(
            "PRAGMA table_info(app_push_subscriptions)"
        ))

    async def fetchrow(self, sql, *args):
        self.operations.append("save")
        if self.fail_upsert:
            raise RuntimeError("fake upsert failure")
        row = dict(self.query(sql, *args).fetchone())
        row["updated_at"] = datetime.fromisoformat(row["updated_at"])
        return row

    async def fetch(self, sql, *args):
        if "FROM web_push_vapid_keys" in sql:
            if self.key_rows is None:
                raise asyncpg.UndefinedTableError()
            if isinstance(self.key_rows, Exception):
                raise self.key_rows
            return self.key_rows
        return list(self.query(sql, *args))

    async def execute(self, sql, *args):
        if "pg_advisory_xact_lock" in sql:
            self.operations.append(("lock", args[0]))
            if self.fail_lock:
                raise RuntimeError("fake advisory lock failure")
            return "SELECT 1"
        if self.fail_disable and "SET enabled = FALSE" in sql:
            self.operations.append("disable")
            raise RuntimeError("fake disable failure")
        if "SET enabled = FALSE" in sql:
            self.operations.append("disable")
        cursor = self.query(sql, *args)
        return f"UPDATE {cursor.rowcount}"

    def row(self, suffix=""):
        return dict(self.sql.execute(
            "SELECT * FROM app_push_subscriptions WHERE endpoint = ?", (ENDPOINT + suffix,)
        ).fetchone())


class FakePushError(Exception):
    def __init__(self, status):
        super().__init__(f"{SECRET} {ENDPOINT}")
        self.response = SimpleNamespace(status_code=status)


@pytest.fixture
def env(monkeypatch):
    for prefix in ("OHVIS", "AADS"):
        for field in ("PUBLIC", "PRIVATE"):
            monkeypatch.delenv(f"{prefix}_WEB_PUSH_VAPID_{field}_KEY", raising=False)
    monkeypatch.setenv("OHVIS_WEB_PUSH_VAPID_PUBLIC_KEY", PUBLIC_A)
    monkeypatch.setenv("OHVIS_WEB_PUSH_VAPID_PRIVATE_KEY", SECRET + "A")
    db = Db()
    monkeypatch.setattr(push, "get_pool", lambda: db)
    monkeypatch.setattr(keys, "get_pool", lambda: db)
    monkeypatch.setattr(push, "_schema_ready", True)
    monkeypatch.setattr(push, "_key_column_cache", None, raising=False)
    state = SimpleNamespace(db=db, calls=[], outcomes=[])

    def webpush(*, subscription_info, vapid_private_key, vapid_claims, **kwargs):
        assert not db.busy
        assert "aud" not in vapid_claims
        vapid_claims["aud"] = "changed"
        state.calls.append((subscription_info["endpoint"], vapid_private_key))
        outcome = state.outcomes.pop(0) if state.outcomes else None
        if isinstance(outcome, Exception):
            raise outcome
        if outcome is not None:
            raise FakePushError(outcome)

    monkeypatch.setitem(sys.modules, "pywebpush", SimpleNamespace(
        webpush=webpush, WebPushException=FakePushError
    ))
    yield state
    db.sql.close()


@pytest.fixture
def two_keys(env, monkeypatch):
    from app.services import web_push_keys as keys

    async def list_signers():
        return [
            keys.Signer(ID_A, PUBLIC_A, "current", lambda: SECRET + "A"),
            keys.Signer(ID_B, PUBLIC_B, "legacy", lambda: SECRET + "B"),
        ]

    monkeypatch.setattr(keys, "list_signers", list_signers)
    env.db.migrate()
    return env


async def save(key=None, suffix="", replaced_endpoint=None):
    body = {"subscription": {
        "endpoint": ENDPOINT + suffix,
        "keys": {"auth": "fake-auth", "p256dh": "fake-p256dh"},
    }}
    if key is not None:
        body["application_server_key"] = key
    if replaced_endpoint is not None:
        body["replaced_endpoint"] = replaced_endpoint
    return await api.save_push_subscription(api.PushSubscriptionBody(**body), "ua", USER)


def insert_row(db, endpoint, user="user", tenant=USER["tenant_id"], enabled=True):
    db.sql.execute(
        "INSERT INTO app_push_subscriptions "
        "(id,tenant_id,user_id,endpoint,subscription,user_agent,enabled,updated_at,last_success_at,last_error,last_error_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (
            str(UUID(int=len(db.sql.execute("SELECT * FROM app_push_subscriptions").fetchall()) + 1)),
            tenant, user, endpoint, "{}", "ua", enabled, "old", "success", "old-error", "old-error-at",
        ),
    )


def row_for(db, endpoint, user="user", tenant=USER["tenant_id"]):
    row = db.sql.execute(
        "SELECT * FROM app_push_subscriptions WHERE endpoint=? AND user_id=? AND tenant_id IS ?",
        (endpoint, user, tenant),
    ).fetchone()
    return dict(row) if row else None


async def test_replaced_endpoint_disables_old_atomically_and_reports_change(env):
    old_endpoint = "https://push.invalid/old-private"
    insert_row(env.db, old_endpoint)
    result = await save(suffix="/new", replaced_endpoint=f" {old_endpoint} ")
    assert result["replaced"] is True
    assert row_for(env.db, old_endpoint)["enabled"] == 0
    assert env.db.row("/new")["enabled"] == 1
    assert env.db.operations[:4] == [
        "BEGIN", ("lock", f"app_push_subscriptions:{USER['tenant_id']}:user"), "save", "disable"
    ]
    again = await save(suffix="/new", replaced_endpoint=old_endpoint)
    assert again["replaced"] is False
    assert env.db.row("/new")["enabled"] == 1


@pytest.mark.parametrize("old_endpoint,owner,tenant", [
    (ENDPOINT + "/new", "user", USER["tenant_id"]),
    ("https://push.invalid/missing-private", "user", USER["tenant_id"]),
    ("https://push.invalid/other-user-private", "other", USER["tenant_id"]),
    ("https://push.invalid/other-tenant-private", "user", "00000000-0000-0000-0000-000000000002"),
])
async def test_replaced_endpoint_only_disables_exact_owner_row(env, old_endpoint, owner, tenant):
    if old_endpoint != "https://push.invalid/missing-private":
        insert_row(env.db, old_endpoint, user=owner, tenant=tenant)
    result = await save(suffix="/new", replaced_endpoint=old_endpoint)
    assert result["replaced"] is False
    assert env.db.row("/new")["enabled"] == 1
    row = row_for(env.db, old_endpoint, owner, tenant)
    assert row is None or row["enabled"] == 1


@pytest.mark.parametrize("failure", ["upsert", "disable"])
async def test_replacement_failure_rolls_back_both_rows(env, failure):
    old_endpoint = "https://push.invalid/rollback-private"
    insert_row(env.db, old_endpoint)
    setattr(env.db, "fail_" + failure, True)
    with pytest.raises(RuntimeError):
        await save(suffix="/new", replaced_endpoint=old_endpoint)
    assert row_for(env.db, old_endpoint)["enabled"] == 1
    assert row_for(env.db, ENDPOINT + "/new") is None


async def test_advisory_lock_failure_rolls_back_before_any_row_changes(env):
    old_endpoint = "https://push.invalid/lock-failure-private"
    insert_row(env.db, old_endpoint)
    env.db.fail_lock = True
    with pytest.raises(RuntimeError, match="fake advisory lock failure"):
        await save(suffix="/new", replaced_endpoint=old_endpoint)
    assert row_for(env.db, old_endpoint)["enabled"] == 1
    assert row_for(env.db, ENDPOINT + "/new") is None
    assert env.db.operations == [
        "BEGIN", ("lock", f"app_push_subscriptions:{USER['tenant_id']}:user")
    ]


async def test_non_replacement_and_delete_do_not_take_advisory_lock(env):
    await save()
    assert not any(isinstance(item, tuple) and item[0] == "lock" for item in env.db.operations)
    env.db.operations.clear()
    await save(suffix="/same", replaced_endpoint=ENDPOINT + "/same")
    await api.delete_push_subscription(
        api.PushSubscriptionBody(subscription=api.PushSubscriptionRequest(
            endpoint=ENDPOINT, keys={"auth": "fake-auth", "p256dh": "fake-p256dh"}
        )), USER,
    )
    assert not any(isinstance(item, tuple) and item[0] == "lock" for item in env.db.operations)


@pytest.mark.parametrize("value", ["   ", "x" * 2049])
async def test_invalid_replaced_endpoint_has_no_changes(env, value):
    with pytest.raises(HTTPException) as exc:
        await save(suffix="/new", replaced_endpoint=value)
    assert (exc.value.status_code, exc.value.detail) == (400, "invalid_replaced_endpoint")
    assert row_for(env.db, ENDPOINT + "/new") is None


async def test_replacement_is_not_applied_on_key_mismatch(two_keys):
    old_endpoint = "https://push.invalid/mismatch-private"
    insert_row(two_keys.db, old_endpoint)
    with pytest.raises(HTTPException) as exc:
        await save(UNKNOWN, "/new", old_endpoint)
    assert exc.value.status_code == 409
    assert row_for(two_keys.db, old_endpoint)["enabled"] == 1
    assert row_for(two_keys.db, ENDPOINT + "/new") is None


async def test_legacy_and_old_schema_replacement_fields(env):
    old_endpoint = "https://push.invalid/legacy-private"
    insert_row(env.db, old_endpoint)
    legacy = await save()
    assert legacy["ok"] and legacy["replaced"] is False
    assert set(legacy["subscription"]) == {"id", "enabled", "updated_at"}
    result = await save(suffix="/new", replaced_endpoint=old_endpoint)
    assert result["replaced"] is True
    assert "vapid_key_id" not in env.db.row("/new")


async def test_replaced_endpoint_is_not_logged_or_returned(env, caplog):
    old_endpoint = "https://push.invalid/redacted-private"
    insert_row(env.db, old_endpoint)
    result = await save(suffix="/new", replaced_endpoint=old_endpoint)
    assert old_endpoint not in str(result) + caplog.text


async def send():
    return await push.send_web_push_to_user(**USER, payload={"title": "test"})


async def test_public_info_and_single_key_mismatch(env, caplog):
    assert await api.get_vapid_public_key() == {
        "configured": True, "public_key": PUBLIC_A, "key_id": ID_A,
    }
    env.db.migrate()
    saved = await save()
    env.outcomes = [403]
    assert await send() == {"sent": 0, "failed": 1}
    assert env.calls == [(ENDPOINT, SECRET + "A")]
    row = env.db.row()
    assert row["enabled"] and row["last_error"] == "push_key_mismatch"
    for value in (SECRET, ENDPOINT, "fake-auth", "fake-p256dh"):
        assert value not in str(saved) + caplog.text + row["last_error"]


async def test_prefixes_and_invalid_config(env, monkeypatch):
    monkeypatch.delenv("OHVIS_WEB_PUSH_VAPID_PRIVATE_KEY")
    monkeypatch.setenv("AADS_WEB_PUSH_VAPID_PRIVATE_KEY", SECRET + "B")
    assert not push.is_web_push_configured()
    assert await api.get_vapid_public_key() == {
        "configured": False, "public_key": PUBLIC_A, "key_id": ID_A,
    }
    monkeypatch.delenv("OHVIS_WEB_PUSH_VAPID_PUBLIC_KEY")
    monkeypatch.setenv("AADS_WEB_PUSH_VAPID_PUBLIC_KEY", PUBLIC_B)
    assert push.is_web_push_configured()
    assert push.vapid_public_key() == PUBLIC_B
    assert push.vapid_private_key() == SECRET + "B"
    assert (await api.get_vapid_public_key())["key_id"] == ID_B
    monkeypatch.setenv("AADS_WEB_PUSH_VAPID_PUBLIC_KEY", "invalid")
    assert await api.get_vapid_public_key() == {
        "configured": False, "public_key": "", "key_id": None,
    }
    assert await send() == {"sent": 0, "failed": 0, "skipped": "vapid_not_configured"}


async def test_signer_lookup_and_safe_repr(two_keys):
    from app.services import web_push_keys as keys

    current = await keys.current_signer()
    legacy = await keys.signer_by_id(ID_B)
    assert current.key_id == ID_A and legacy.key_id == ID_B
    assert await keys.signer_by_id("0" * 16) is None
    for signer in (current, legacy, keys.environment_keys()):
        assert SECRET not in repr(signer) + str(signer)
    assert await api.get_vapid_public_key() == {
        "configured": True, "public_key": PUBLIC_A, "key_id": ID_A,
    }


async def test_mixed_subscriptions_and_old_client(two_keys):
    await save(PUBLIC_A + "=", "/a")
    await save(PUBLIC_B, "/b")
    await save(None, "/b")
    await save()
    assert two_keys.db.row("/a")["vapid_key_id"] == ID_A
    assert two_keys.db.row("/b")["vapid_key_id"] == ID_B
    assert two_keys.db.row()["vapid_key_id"] is None
    assert await send() == {"sent": 3, "failed": 0}
    assert sorted(two_keys.calls) == [
        (ENDPOINT, SECRET + "A"), (ENDPOINT + "/a", SECRET + "A"),
        (ENDPOINT + "/b", SECRET + "B"),
    ]
    assert two_keys.db.row()["vapid_key_id"] == ID_A


@pytest.mark.parametrize("key", ["", "!", PUBLIC_A[:-1], PUBLIC_A + "!", "A" * 87, SECRET])
async def test_invalid_key_rejected_before_storage(two_keys, key):
    with pytest.raises(HTTPException) as exc:
        await save(key)
    assert (exc.value.status_code, exc.value.detail) == (400, "invalid_application_server_key")
    assert SECRET not in str(exc.value) and ENDPOINT not in str(exc.value)
    assert not two_keys.db.probes


async def test_unknown_key_rejected_before_storage(two_keys):
    with pytest.raises(HTTPException) as exc:
        await save(UNKNOWN)
    assert (exc.value.status_code, exc.value.detail) == (409, {"code": "push_key_mismatch"})
    assert not two_keys.db.probes


async def test_known_key_replaces_previous_registration(two_keys):
    await save(PUBLIC_A)
    await save(PUBLIC_B)
    assert two_keys.db.row()["vapid_key_id"] == ID_B
    assert await send() == {"sent": 1, "failed": 0}
    assert two_keys.calls == [(ENDPOINT, SECRET + "B")]


@pytest.mark.parametrize("initial,status,expected,order", [
    (None, 403, ID_B, "AB"), (PUBLIC_B, 401, ID_A, "BA"),
])
async def test_key_recovery(two_keys, initial, status, expected, order):
    await save(initial)
    two_keys.outcomes = [status, None]
    assert await send() == {"sent": 1, "failed": 0}
    assert two_keys.calls == [(ENDPOINT, SECRET + letter) for letter in order]
    assert two_keys.db.row()["vapid_key_id"] == expected


async def test_exhausted_signers(two_keys):
    await save()
    two_keys.outcomes = [403, 403]
    assert await send() == {"sent": 0, "failed": 1}
    assert len(two_keys.calls) == 2
    row = two_keys.db.row()
    assert row["enabled"] and row["last_error"] == "push_key_mismatch"
    assert row["vapid_key_id"] is None


async def test_retry_stops_at_service_failure(two_keys):
    await save()
    two_keys.outcomes = [401, 500]
    assert await send() == {"sent": 0, "failed": 1}
    assert len(two_keys.calls) == 2
    row = two_keys.db.row()
    assert row["enabled"] and row["last_error"] == "webpush:500"
    assert row["vapid_key_id"] is None


async def test_three_keys_attempted_once_each(two_keys, monkeypatch):
    from app.services import web_push_keys as keys

    existing = await keys.list_signers()
    third_id = keys.key_id_for_public_key(UNKNOWN)

    async def list_signers():
        return [*existing, keys.Signer(third_id, UNKNOWN, "legacy", lambda: SECRET + "C")]

    monkeypatch.setattr(keys, "list_signers", list_signers)
    await save(PUBLIC_B)
    two_keys.outcomes = [403, 401, None]
    assert await send() == {"sent": 1, "failed": 0}
    assert two_keys.calls == [(ENDPOINT, SECRET + letter) for letter in "BAC"]
    assert two_keys.db.row()["vapid_key_id"] == third_id


async def test_retired_signer(two_keys):
    await save()
    two_keys.db.sql.execute("UPDATE app_push_subscriptions SET vapid_key_id='0000000000000000'")
    assert await send() == {"sent": 0, "failed": 1}
    assert not two_keys.calls
    row = two_keys.db.row()
    assert row["enabled"] and row["last_error"] == "push_key_unavailable"


@pytest.mark.parametrize("outcome,error,enabled", [
    (404, "webpush:404", False), (410, "webpush:410", False),
    (500, "webpush:500", True), (FakePushError(None), "webpush:unknown", True),
    (TimeoutError(f"{SECRET} {ENDPOINT}"), "TimeoutError", True),
])
async def test_failure_without_retry(two_keys, outcome, error, enabled, caplog):
    await save(PUBLIC_B)
    two_keys.outcomes = [outcome]
    assert await send() == {"sent": 0, "failed": 1}
    assert two_keys.calls == [(ENDPOINT, SECRET + "B")]
    row = two_keys.db.row()
    assert row["last_error"] == error and bool(row["enabled"]) is enabled
    assert SECRET not in caplog.text and ENDPOINT not in caplog.text


async def test_old_schema_and_cache_expiry(env, monkeypatch):
    clock = SimpleNamespace(now=10)
    monkeypatch.setattr(push, "monotonic", lambda: clock.now, raising=False)
    await save(PUBLIC_A)
    assert await send() == {"sent": 1, "failed": 0}
    assert env.calls == [(ENDPOINT, SECRET + "A")]
    assert "vapid_key_id" not in env.db.row()
    env.db.migrate()
    clock.now += 59
    await save()
    assert env.db.probes == 1 and env.db.row()["vapid_key_id"] is None
    clock.now += 1
    await send()
    assert env.db.probes == 2 and env.db.row()["vapid_key_id"] == ID_A


@pytest.mark.parametrize("initial,outcomes", [(None, [None]), (PUBLIC_A, [403, None])])
async def test_concurrent_registration_wins(two_keys, monkeypatch, initial, outcomes):
    await save(initial)
    two_keys.outcomes = outcomes
    original = push.asyncio.to_thread

    async def concurrent(*args, **kwargs):
        result = await original(*args, **kwargs)
        two_keys.db.sql.execute("UPDATE app_push_subscriptions SET vapid_key_id='0000000000000000'")
        return result

    monkeypatch.setattr(push.asyncio, "to_thread", concurrent)
    assert await send() == {"sent": 1, "failed": 0}
    assert two_keys.db.row()["vapid_key_id"] == "0000000000000000"


async def test_chat_failure_redacted(env, monkeypatch, caplog):
    def unavailable():
        raise RuntimeError(f"{SECRET} {ENDPOINT}")

    monkeypatch.setattr(push, "get_pool", unavailable)
    result = await push.notify_chat_response_complete(
        session_id=USER["tenant_id"], assistant_message_id="test"
    )
    assert result["failed"] == 1
    assert SECRET not in str(result) + caplog.text and ENDPOINT not in str(result) + caplog.text


def test_additive_migration():
    root = Path(__file__).resolve().parents[2] / "migrations"
    name = "20261231_app_push_vapid_key_id"
    up = (root / f"{name}.sql").read_text().upper()
    down = (root / "rollback" / f"{name}.down.sql").read_text().upper()
    assert "UPDATE" not in up and "UPDATE" not in down
    assert "ADD COLUMN IF NOT EXISTS VAPID_KEY_ID TEXT" in up
    assert "DROP COLUMN IF EXISTS VAPID_KEY_ID" in down
    assert "^[0-9A-F]{16}$" in up and "CHECK" in up
    assert "ALTER" not in push.PUSH_TABLE_DDL


def key_row(key_id, public, status, *, source="managed", leaked=False):
    return dict(key_id=key_id, public_key=public, status=status, source=source,
                is_leaked=leaked, encrypted_private_key="test-cipher" if source == "managed" else None,
                created_at=None, activated_at=None)


async def test_no_current_uses_environment_only(env):
    env.db.key_rows = [key_row(ID_B, PUBLIC_B, "legacy")]
    assert [s.key_id for s in await keys.list_signers()] == [ID_A]
    assert (await api.get_vapid_public_key())["configured"]
    await save()
    assert (await send())["sent"] == 1
    assert env.calls == [(ENDPOINT, SECRET + "A")]


async def test_no_current_cannot_restore_leaked_environment(env):
    env.db.key_rows = [key_row(ID_A, PUBLIC_A, "legacy", source="environment", leaked=True)]
    assert not await keys.list_signers()
    assert not (await api.get_vapid_public_key())["configured"]


async def test_candidate_and_destroyed_are_not_signers(env):
    env.db.key_rows = [key_row(ID_A, PUBLIC_A, "current", source="environment"),
                       key_row(ID_B, PUBLIC_B, "candidate"),
                       key_row(keys.key_id_for_public_key(UNKNOWN), UNKNOWN, "destroyed")]
    assert [s.key_id for s in await keys.list_signers()] == [ID_A]


@pytest.mark.parametrize("error", [RuntimeError, asyncpg.UndefinedColumnError])
async def test_store_failure_skips_all_delivery(env, caplog, error):
    env.db.key_rows = error(SECRET)
    assert await keys.list_signers() == []
    assert (await api.get_vapid_public_key())["configured"] is False
    assert (await send())["sent"] == 0 and not env.calls
    assert error.__name__ in caplog.text and SECRET not in caplog.text


async def test_signer_filter_and_lazy_decryption(env, monkeypatch, caplog):
    from app.core import credential_vault

    env.db.migrate()
    env.db.key_rows = [key_row(ID_B, PUBLIC_B, "current")]
    calls = []

    def decrypt(cipher):
        calls.append(cipher)
        raise ValueError(SECRET + cipher)

    monkeypatch.setattr(credential_vault, "decrypt_value", decrypt)
    signers = await keys.list_signers()
    assert [(s.key_id, s.status) for s in signers] == [(ID_B, "current"), (ID_A, "legacy")]
    assert not calls and "test-cipher" not in repr(signers)
    await save(PUBLIC_B, "/b")
    await save(PUBLIC_A, "/a")
    assert not calls
    assert await send() == {"sent": 1, "failed": 1}
    assert calls == ["test-cipher"] and env.calls == [(ENDPOINT + "/a", SECRET + "A")]
    assert env.db.row("/b")["enabled"]
    assert SECRET not in caplog.text and "test-cipher" not in caplog.text
    env.db.key_rows.append(key_row(ID_A, PUBLIC_A, "legacy", source="environment", leaked=True))
    env.calls.clear()
    assert (await send())["sent"] == 0 and not env.calls
    assert env.db.row("/a")["enabled"]
    with pytest.raises(HTTPException) as exc:
        await save(PUBLIC_A, "/new")
    assert (exc.value.status_code, exc.value.detail) == (409, {"code": "push_key_mismatch"})


async def test_obys_uses_own_config(env, monkeypatch):
    monkeypatch.setenv("OBYS_WEB_PUSH_VAPID_PUBLIC_KEY", PUBLIC_B)
    monkeypatch.setenv("OBYS_WEB_PUSH_VAPID_PRIVATE_KEY", SECRET + "B")
    env.db.key_rows = RuntimeError()
    assert await keys.list_signers() == []
    assert obys.configured() and obys.public_key() == PUBLIC_B
