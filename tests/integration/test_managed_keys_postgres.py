"""MANAGED_KEYS_TEST_DATABASE_URL로 지정한 일회용 PostgreSQL의 임시 스키마만 사용한다."""
from __future__ import annotations

import asyncio
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI

from app.api import admin_managed_keys as api
from app.services import managed_key_store as store

asyncpg = pytest.importorskip("asyncpg")
URL = os.getenv("MANAGED_KEYS_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="MANAGED_KEYS_TEST_DATABASE_URL 미설정")
MIGRATIONS = Path(__file__).resolve().parents[2] / "migrations"
UP = (MIGRATIONS / "20261231_managed_keys.sql").read_text()
VERIFY = (MIGRATIONS / "20261231_managed_keys.verify.sql").read_text()
DOWN = (MIGRATIONS / "rollback/20261231_managed_keys.down.sql").read_text()
BASE = "/api/v1/admin/managed-keys"
PASSWORD = "fake-only-password"
VALUE = "sk-ant-usr-" + "U" * 40
COMMON = dict(alias="pg-test", display_name="시험 키", owner_label="시험팀", purpose="시험", password=PASSWORD)
EXTERNAL = dict(COMMON, provider="claude", value=VALUE)


@pytest.fixture
async def isolated(monkeypatch):
    schema = "test_managed_" + uuid4().hex
    admin = await asyncpg.connect(URL)
    try:
        await admin.execute(f'CREATE SCHEMA "{schema}"')
        async with asyncpg.create_pool(
            URL, min_size=1, max_size=5, server_settings={"search_path": schema},
        ) as pool:
            async with pool.acquire() as conn, conn.transaction():
                assert await conn.fetchval("SELECT current_schema()") == schema
                await conn.execute((MIGRATIONS / "20261228_server_runtime_secrets.sql").read_text())
                await conn.execute(UP)
                await conn.execute(UP)
                await conn.execute(VERIFY)

            tenant = uuid4()
            app = FastAPI()

            async def current():
                return dict(auth_type="human_session", user_id="pg-admin", email="pg@example.invalid",
                            tenant_id=str(tenant), is_internal_admin=True)

            async def verify(email, password):
                return password == PASSWORD

            vault = Fernet(Fernet.generate_key())
            monkeypatch.setattr(store.credential_vault, "_get_fernet", lambda: vault)
            monkeypatch.setattr(api.reauth, "_verify_own_password", verify)
            monkeypatch.setattr(api, "get_pool", lambda: pool)
            api.reauth.reset_reauth_rate_limit()
            app.include_router(api.router, prefix="/api/v1")
            app.dependency_overrides[api.get_current_user] = current
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                yield client, pool, tenant
    finally:
        api.reauth.reset_reauth_rate_limit()
        try:
            await admin.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        finally:
            await admin.close()


async def test_migrate_twice_verify_and_rollback(isolated):
    client, pool, _ = isolated
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute(DOWN)
        for table in ("managed_keys", "managed_key_versions", "managed_key_audit_logs"):
            assert await conn.fetchval("SELECT to_regclass($1)", table) is None
        assert await conn.fetchval("SELECT to_regclass('server_runtime_secret_audit_logs')") is not None
    assert (await client.get(BASE)).status_code == 503
    assert (await client.post(BASE + "/external", json=EXTERNAL)).status_code == 503


async def test_versions_tenant_race_and_revocation(isolated):
    client, pool, tenant = isolated
    created = await client.post(BASE + "/external", json=EXTERNAL)
    assert created.status_code == 201
    key = created.json()["key"]
    assert key["status"] == "disabled" and key["current_version"] == 1
    url = BASE + "/" + key["id"]
    assert (await client.post(BASE + "/external", json=EXTERNAL)).status_code == 409
    other = dict(tenant_id=uuid4(), actor_user_id="other", client_ip=None, action="disable")
    async with pool.acquire() as conn:
        assert await store.list_keys(conn, other["tenant_id"]) == []
        with pytest.raises(store.ManagedKeyError, match="key_not_found"):
            await store.write_key(conn, audit=other, body={"expected_revision": 1}, key_id=key["id"])

    async def replace(suffix):
        async with pool.acquire() as conn:
            audit = dict(tenant_id=tenant, actor_user_id="admin-" + suffix, client_ip=None, action="replace")
            try:
                await store.write_key(conn, audit=audit, body=dict(expected_revision=1, value=VALUE + suffix),
                                      key_id=key["id"])
                return "ok"
            except store.ManagedKeyError as exc:
                return exc.code

    assert sorted(await asyncio.gather(replace("a"), replace("b"))) == ["ok", "revision_conflict"]
    rows = await pool.fetch(
        """SELECT state, encrypted_value IS NOT NULL AND encrypted_value <> $1 AS protected
             FROM managed_key_versions ORDER BY version""", VALUE,
    )
    assert [tuple(r) for r in rows] == [("retired", True), ("current", True)]
    with pytest.raises(asyncpg.UniqueViolationError):
        await pool.execute(
            """INSERT INTO managed_key_versions (tenant_id,key_id,version,state,encrypted_value,created_by)
               VALUES ($1,$2,3,'current','test-cipher','test')""", tenant, key["id"],
        )
    with pytest.raises(asyncpg.CheckViolationError):
        await pool.execute("UPDATE managed_key_versions SET state='current' WHERE state='retired'")

    async def change(action, rev, **fields):
        return await client.post(url + "/" + action, json=dict(password=PASSWORD, expected_revision=rev, **fields))

    assert (await change("enable", 2)).json()["key"]["status"] == "active"
    await pool.execute("UPDATE managed_keys SET expires_at = now() - interval '1 minute'")
    assert (await client.get(url)).json()["key"]["effective_status"] == "expired"
    assert (await change("disable", 3)).status_code == 200
    assert (await change("enable", 4)).json()["detail"]["code"] == "key_expired"
    future = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat()
    assert (await change("expiry", 4, expires_at=future)).status_code == 200
    assert (await change("enable", 5)).status_code == 200
    revoked = await change("revoke", 6, confirm_alias=key["alias"], reason="rotated_out")
    assert revoked.json()["issuer_revocation_required"] is True
    assert await pool.fetchval(
        """SELECT count(*) FROM managed_key_versions
            WHERE state='destroyed' AND encrypted_value IS NULL AND destroyed_at IS NOT NULL"""
    ) == 2
    for action in ("enable", "replace"):
        assert (await change(action, 7)).json()["detail"]["code"] == "key_revoked"
    for status in ("active", "disabled"):
        with pytest.raises(asyncpg.CheckViolationError):
            await pool.execute("UPDATE managed_keys SET status=$1, revoked_reason=NULL", status)
    for statement in ("DELETE FROM managed_key_audit_logs", "UPDATE managed_key_audit_logs SET reason='test'"):
        with pytest.raises(asyncpg.CheckViolationError):
            await pool.execute(statement)
    assert await pool.fetchval("SELECT count(*) FROM managed_key_audit_logs WHERE reason='key_revoked'") == 2


async def test_references_and_internal(isolated):
    client, pool, tenant = isolated
    ref = await client.post(BASE + "/reference", json=dict(COMMON, reference_label="보호 금고"))
    assert ref.status_code == 201
    key = ref.json()["key"]
    assert key["current_version"] is None
    with pytest.raises(asyncpg.CheckViolationError):
        await pool.execute(
            """INSERT INTO managed_key_versions (tenant_id,key_id,version,state,encrypted_value,created_by)
               VALUES ($1,$2,1,'current','test-cipher','test')""", tenant, key["id"],
        )
    with pytest.raises(asyncpg.CheckViolationError):
        await pool.execute("UPDATE managed_keys SET current_version=1")
    internal = await client.post(BASE + "/internal", json=dict(COMMON, alias="internal", key_type="hmac_signing_256"))
    url = BASE + "/" + internal.json()["key"]["id"]
    replaced = await client.post(url + "/replace", json=dict(password=PASSWORD, expected_revision=1))
    assert replaced.json()["key"]["current_version"] == 2
    assert await pool.fetchval("SELECT count(DISTINCT encrypted_value) FROM managed_key_versions") == 2


@pytest.mark.parametrize("failure", ["audit", "commit", "encryption"])
async def test_replace_failure_preserves_previous_version(isolated, monkeypatch, failure):
    client, pool, _ = isolated
    result = await client.post(BASE + "/external", json=EXTERNAL)
    url = BASE + "/" + result.json()["key"]["id"]
    if failure == "encryption":
        monkeypatch.setattr(store.credential_vault, "encrypt_value", lambda value: value)
    else:
        timing = "DEFERRED" if failure == "commit" else "IMMEDIATE"
        await pool.execute(f"""
            CREATE FUNCTION reject_success() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'test failure';
            END $$;
            CREATE CONSTRAINT TRIGGER fail_write AFTER INSERT ON managed_key_audit_logs
            DEFERRABLE INITIALLY {timing} FOR EACH ROW WHEN (NEW.outcome='success')
            EXECUTE FUNCTION reject_success();
        """)
    failed = await client.post(url + "/replace", json=dict(password=PASSWORD, value=VALUE + "b", expected_revision=1))
    assert failed.status_code == 503 and VALUE not in failed.text and PASSWORD not in failed.text
    assert await pool.fetchval("SELECT revision FROM managed_keys") == 1
    assert await pool.fetchval("SELECT count(*) FROM managed_key_versions") == 1
    assert await pool.fetchval("SELECT state FROM managed_key_versions") == "current"
    assert await pool.fetchval("SELECT count(*) FROM managed_key_audit_logs WHERE outcome='success'") == 1
    assert await pool.fetchval("SELECT count(*) FROM managed_key_audit_logs WHERE outcome='rejected'") == 1


async def test_lock_and_shared_window(isolated, monkeypatch):
    client, pool, _ = isolated
    monkeypatch.setenv("SERVER_SECRET_REAUTH_MAX_ATTEMPTS", "2")
    async with pool.acquire() as conn:
        await conn.fetchval("SELECT pg_advisory_lock(hashtextextended('server-secret-reauth:pg-admin', 0))")
        try:
            busy = await client.post(BASE + "/external", json=EXTERNAL)
            assert busy.status_code == 429 and busy.json()["detail"]["code"] == "reauth_in_progress"
        finally:
            await conn.fetchval("SELECT pg_advisory_unlock(hashtextextended('server-secret-reauth:pg-admin', 0))")
    for _ in range(2):
        api.reauth.reset_reauth_rate_limit()
        rejected = await client.post(BASE + "/external", json=dict(EXTERNAL, password="wrong"))
        assert rejected.status_code == 403
    api.reauth.reset_reauth_rate_limit()
    assert (await client.post(BASE + "/external", json=EXTERNAL)).status_code == 429
    assert await pool.fetchval("SELECT count(*) FROM managed_keys") == 0
    await pool.execute("UPDATE server_runtime_secret_audit_logs SET created_at=now()-interval '1 day'")
    assert (await client.post(BASE + "/external", json=EXTERNAL)).status_code == 201
