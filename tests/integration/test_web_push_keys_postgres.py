"""격리 PostgreSQL에서만 실행한다. 시험마다 고유 스키마와 두 개의 연결 풀을 쓴다."""
import asyncio
import base64
import os
from contextlib import AsyncExitStack
from pathlib import Path
from uuid import uuid4

import asyncpg
import pytest
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives.asymmetric import ec

from app.services import web_push_key_store as store
from app.services import web_push_keys as keys

pytestmark = pytest.mark.skipif(not os.getenv("WEB_PUSH_TEST_DATABASE_URL"), reason="WEB_PUSH_TEST_DATABASE_URL 미설정")
ROOT = Path(__file__).resolve().parents[2] / "migrations"
NAME = "20261231_web_push_vapid_keys"
UP = (ROOT / f"{NAME}.sql").read_text()
VERIFY = (ROOT / f"{NAME}.verify.sql").read_text()
DOWN = (ROOT / "rollback" / f"{NAME}.down.sql").read_text()


@pytest.fixture
async def pools(monkeypatch):
    url = os.environ["WEB_PUSH_TEST_DATABASE_URL"]
    schema = "vapid_test_" + uuid4().hex
    admin = await asyncpg.connect(url)
    try:
        await admin.execute(f"CREATE SCHEMA {schema}")
        try:
            async with AsyncExitStack() as stack:
                settings = {"search_path": schema, "lock_timeout": "5s", "statement_timeout": "10s"}
                pools = [await stack.enter_async_context(asyncpg.create_pool(
                    url, min_size=1, max_size=4, server_settings=settings,
                )) for _ in range(2)]
                await pools[0].execute("""
                    CREATE TABLE app_push_subscriptions(tenant_id UUID, enabled BOOLEAN, vapid_key_id TEXT)
                """)
                monkeypatch.setattr(store.credential_vault, "_VAULT_KEY", Fernet.generate_key())
                monkeypatch.setattr(store.credential_vault, "_VAULT_PREVIOUS_KEYS", ())
                scalar = ec.generate_private_key(ec.SECP256R1()).private_numbers().private_value
                private = base64.urlsafe_b64encode(scalar.to_bytes(32, "big")).decode().rstrip("=")
                public = keys.public_from_private(private)
                env = keys.EnvironmentKeys(public, private, keys.key_id_for_public_key(public))
                monkeypatch.setattr(keys, "environment_keys", lambda: env)
                monkeypatch.setattr(keys, "get_pool", lambda: pools[0])
                yield pools
        finally:
            await admin.execute(f"DROP SCHEMA {schema} CASCADE")
    finally:
        await admin.close()


async def write(pool, revision, action="candidate", key_id=None, **body):
    audit = dict(tenant_id=uuid4(), actor_user_id=str(uuid4()), client_ip="127.0.0.1", action=action)
    async with pool.acquire() as conn:
        try:
            return await store.write_key(conn, audit=audit, key_id=key_id,
                                         body=dict(body, expected_revision=revision))
        except store.KeyErrorResponse as exc:
            return exc.detail["code"]


async def race(*requests):
    results = await asyncio.wait_for(asyncio.gather(*requests), 15)
    assert results.count("revision_conflict") == 1
    return next(result for result in results if isinstance(result, dict))


async def test_migration_guards_and_down(pools):
    pool = pools[0]
    env = keys.environment_keys()
    assert (await keys.current_signer()).key_id == env.key_id
    await pool.execute(UP)
    await pool.execute(UP)
    await pool.execute(VERIFY)
    assert (await keys.current_signer()).key_id == env.key_id
    result = await write(pool, 1)
    candidate = result["key"]["key_id"]
    await pool.execute(UP)
    assert await pool.fetchval("SELECT revision FROM web_push_key_state") == 2
    with pytest.raises(asyncpg.UniqueViolationError):
        await pool.execute("""INSERT INTO web_push_vapid_keys(key_id,public_key,source,status,created_by)
                              VALUES ('1111111111111111','foo','environment','candidate','test')""")
    await write(pool, 2, "activate", candidate)
    with pytest.raises(asyncpg.UniqueViolationError):
        await pool.execute("UPDATE web_push_vapid_keys SET status='current' WHERE key_id=$1", env.key_id)
    await write(pool, 3, "mark_leaked", env.key_id, confirm_affected_count=0)
    for sql in (
        "UPDATE web_push_vapid_keys SET is_leaked=FALSE WHERE is_leaked",
        "UPDATE web_push_vapid_keys SET source='managed', encrypted_private_key='test' WHERE is_leaked",
        "UPDATE web_push_vapid_keys SET encrypted_private_key='test' WHERE source='environment'",
        "UPDATE web_push_vapid_keys SET encrypted_private_key=NULL WHERE source='managed'",
        "UPDATE web_push_key_audit_logs SET reason='test'",
        "INSERT INTO web_push_key_state(singleton) VALUES (FALSE)",
    ):
        with pytest.raises(asyncpg.CheckViolationError):
            await pool.execute(sql)
    for table in ("web_push_vapid_keys", "web_push_key_state", "web_push_key_audit_logs"):
        for command in ("DELETE FROM", "TRUNCATE"):
            with pytest.raises(asyncpg.CheckViolationError):
                await pool.execute(f"{command} {table}")
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("UPDATE web_push_vapid_keys SET status='legacy' WHERE status='current'")
            with pytest.raises(asyncpg.CheckViolationError):
                async with conn.transaction():
                    await conn.execute("UPDATE web_push_vapid_keys SET status='current' WHERE is_leaked")
            await conn.execute("UPDATE web_push_vapid_keys SET status='current' WHERE key_id=$1", candidate)
    await pool.execute(VERIFY)
    await pool.execute(DOWN)
    await pool.execute(DOWN)
    assert await pool.fetchval("SELECT to_regclass('web_push_vapid_keys')") is None
    assert await pool.fetchval("SELECT to_regclass('app_push_subscriptions')") is not None


async def test_concurrent_writes_and_visibility(pools, monkeypatch):
    left, right = pools
    await left.execute(UP)
    first = await race(write(left, 1), write(right, 1))
    current = first["key"]["key_id"]
    env = keys.environment_keys().key_id
    await race(write(left, 2, "activate", current), write(right, 2, "activate", current))
    for pool in pools:
        monkeypatch.setattr(keys, "get_pool", lambda: pool)
        assert {s.key_id: s.status for s in await keys.list_signers()} == {current: "current", env: "legacy"}
    revision = 3
    for _ in range(12):
        created = await write(left, revision)
        candidate = created["key"]["key_id"]
        revision += 1
        await race(write(left, revision, "activate", candidate),
                   write(right, revision, "mark_leaked", current,
                         confirm_affected_count=0, activate_key_id=candidate))
        revision += 1
        for pool in pools:
            async with pool.acquire() as conn:
                listing = await store.list_keys(conn)
            assert listing["revision"] == revision
            assert listing["current_key_id"] == candidate
            assert sum(k["status"] == "current" for k in listing["keys"]) == 1
            assert not any(k["is_leaked"] and k["status"] == "current" for k in listing["keys"])
        current = candidate
    assert await left.fetchval("SELECT count(*) FROM web_push_key_audit_logs") == revision - 1
    await left.execute(VERIFY)


async def test_db_failure_does_not_use_environment(pools, caplog):
    pool = pools[0]
    await pool.execute(UP)
    await pool.execute("ALTER TABLE web_push_vapid_keys DROP COLUMN activated_at")
    assert await keys.list_signers() == []
    assert not (await keys.current_public_key_info())["configured"]
    assert "UndefinedColumnError" in caplog.text
    assert keys.environment_keys().private_key not in caplog.text
