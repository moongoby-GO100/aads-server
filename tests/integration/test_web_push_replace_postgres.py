"""Concurrent web push subscription replacement against an isolated PostgreSQL DB."""
from __future__ import annotations

import asyncio
import os
from urllib.parse import urlparse
from uuid import uuid4

import asyncpg
import httpx
import pytest
from fastapi import FastAPI, Header

from app.api import notifications
from app.auth import get_current_user
from app.services import push_notifications


def resolve_test_database_url():
    url = os.environ.get("WEB_PUSH_TEST_DATABASE_URL")
    try:
        parsed = urlparse(url or "")
        allowed = (parsed.scheme in {"postgres", "postgresql"} and bool(parsed.hostname)
                   and not parsed.query and not parsed.fragment
                   and parsed.path.removeprefix("/").endswith("_test")
                   and "/" not in parsed.path.removeprefix("/"))
    except ValueError:
        allowed = False
    if not url or not allowed:
        pytest.skip("WEB_PUSH_TEST_DATABASE_URL must name an isolated *_test PostgreSQL database")
    return url


async def connect_test_database(url):
    try:
        return await asyncpg.connect(url, timeout=5)
    except Exception:
        pytest.fail("Web push test database connection failed (connection details redacted)", pytrace=False)


async def exercise():
    url = resolve_test_database_url()
    admin = await connect_test_database(url)
    schema = "web_push_replace_test_" + uuid4().hex
    created = False
    pool = None
    app = FastAPI()
    app.include_router(notifications.router)
    tenant = str(uuid4())
    user = "push-user"

    async def test_user(x_test_user: str = Header(user), x_test_tenant: str = Header(tenant)):
        return {"user_id": x_test_user, "tenant_id": x_test_tenant}

    app.dependency_overrides[get_current_user] = test_user
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
                               base_url="http://test")
    previous_pool = push_notifications.get_pool
    previous_ready = push_notifications._schema_ready
    outcome = "failed"
    try:
        await admin.execute(f'CREATE SCHEMA "{schema}"')
        created = True
        await admin.execute(f'SET search_path TO "{schema}"')
        await admin.execute("""CREATE TABLE app_push_subscriptions (
            id uuid PRIMARY KEY, tenant_id uuid, user_id text NOT NULL, endpoint text NOT NULL,
            subscription jsonb NOT NULL, user_agent text, enabled boolean NOT NULL DEFAULT true,
            last_success_at timestamptz, last_error text, last_error_at timestamptz,
            created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
            UNIQUE NULLS NOT DISTINCT (tenant_id,user_id,endpoint))""")
        # Connections are opened up front so that paired requests really overlap.
        pool = await asyncpg.create_pool(url, min_size=8, max_size=8, timeout=5, server_settings={
            "search_path": schema, "statement_timeout": "10s"})
        push_notifications.get_pool = lambda: pool
        push_notifications._schema_ready = True

        def body(endpoint, replaced=None):
            value = {"subscription": {"endpoint": endpoint,
                                      "keys": {"auth": "fake-auth", "p256dh": "fake-p256dh"}}}
            if replaced is not None:
                value["replaced_endpoint"] = replaced
            return value

        async def post(endpoint, replaced=None, *, owner=user, scope=tenant):
            return await client.post("/notifications/push-subscriptions", json=body(endpoint, replaced),
                                     headers={"x-test-user": owner, "x-test-tenant": scope})

        async def rows(owner=user, scope=tenant):
            return await admin.fetch("""SELECT endpoint,enabled FROM app_push_subscriptions
                WHERE user_id=$1 AND tenant_id=$2::uuid ORDER BY endpoint""", owner, scope)

        async def seed(endpoints, owner=user, scope=tenant):
            for endpoint in endpoints:
                await admin.execute("""INSERT INTO app_push_subscriptions
                    (id,tenant_id,user_id,endpoint,subscription) VALUES ($1,$2::uuid,$3,$4,'{}')""",
                                    uuid4(), scope, owner, endpoint)

        async def cross_race(prefix, seeded):
            # Fresh endpoints every round: reusing one pair hides the unseeded race.
            for i in range(20):
                a, b = f"{prefix}/{i}/A", f"{prefix}/{i}/B"
                if seeded:
                    await seed((a, b))
                results = await asyncio.gather(post(b, a), post(a, b))
                assert [response.status_code for response in results] == [201, 201]
                pair = {row["endpoint"]: row["enabled"] for row in await rows()
                        if row["endpoint"] in {a, b}}
                assert set(pair) == {a, b}
                assert sum(pair.values()) == 1

        await cross_race("https://push.invalid/existing", seeded=True)
        await cross_race("https://push.invalid/first", seeded=False)

        a, b = "https://push.invalid/six/A", "https://push.invalid/six/B"
        await seed((a, b))
        same = await asyncio.gather(*(post(b, a) for _ in range(6)))
        assert all(response.status_code == 201 for response in same)
        assert sum(response.json()["replaced"] is True for response in same) == 1

        # Replacement, ordinary upsert, and DELETE contend on the same two rows.
        async def delete(endpoint):
            return await client.request("DELETE", "/notifications/push-subscriptions",
                                        json=body(endpoint), headers={"x-test-user": user,
                                        "x-test-tenant": tenant})
        for i in range(20):
            mixed_a, mixed_b = f"https://push.invalid/mixed/{i}/A", f"https://push.invalid/mixed/{i}/B"
            await seed((mixed_a, mixed_b))
            mixed = await asyncio.gather(post(mixed_b, mixed_a), post(mixed_a), delete(mixed_b),
                                         post(mixed_a, mixed_b), delete(mixed_a))
            assert all(response.status_code < 400 for response in mixed)

        # A failing disable trigger must roll back insertion and preserve the old row.
        old, fresh = "https://push.invalid/trigger/old", "https://push.invalid/trigger/new"
        await seed((old,))
        await admin.execute("""CREATE FUNCTION fail_push_disable() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN IF OLD.endpoint LIKE '%/trigger/old' AND NEW.enabled=FALSE THEN
            RAISE EXCEPTION 'test disable failure';
            END IF; RETURN NEW; END $$""")
        await admin.execute("""CREATE TRIGGER fail_push_disable BEFORE UPDATE ON app_push_subscriptions
            FOR EACH ROW EXECUTE FUNCTION fail_push_disable()""")
        failed = await post(fresh, old)
        assert failed.status_code >= 500
        old_row = await admin.fetchrow("SELECT enabled FROM app_push_subscriptions WHERE endpoint=$1", old)
        assert old_row["enabled"] is True
        assert await admin.fetchval("SELECT count(*) FROM app_push_subscriptions WHERE endpoint=$1", fresh) == 0
        await admin.execute("DROP TRIGGER fail_push_disable ON app_push_subscriptions")
        await admin.execute("DROP FUNCTION fail_push_disable()")

        foreign_user, foreign_tenant = "other-user", str(uuid4())
        protected = ("https://push.invalid/protected/user", "https://push.invalid/protected/tenant")
        await seed((protected[0],), owner=foreign_user)
        await seed((protected[1],), scope=foreign_tenant)
        response = await post("https://push.invalid/protected/new", protected[0])
        assert response.status_code == 201 and response.json()["replaced"] is False
        assert (await admin.fetchval("SELECT enabled FROM app_push_subscriptions WHERE endpoint=$1", protected[0]))
        assert (await admin.fetchval("SELECT enabled FROM app_push_subscriptions WHERE endpoint=$1", protected[1]))
        outcome = "passed"
    finally:
        push_notifications.get_pool = previous_pool
        push_notifications._schema_ready = previous_ready
        await client.aclose()
        if pool is not None:
            await pool.close()
        if created:
            await admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
        await admin.close()
        print(f"web_push_replace_schema={schema} result={outcome} removed={created}", flush=True)


def test_postgres_concurrent_replace_and_rollback():
    asyncio.run(exercise())
