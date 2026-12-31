"""Use the runner finalization tests' disposable PostgreSQL 15 *_test server.

RUNNER_FINALIZE_TEST_DATABASE_URL needs CREATEDB. Each case uses a fresh database
so the verifiers can inspect public, including after a failed transaction.
"""
import hashlib
import os
import re
import subprocess
from pathlib import Path
from urllib.parse import unquote, urlsplit
from uuid import uuid4

import pytest

MIGRATIONS = Path(__file__).resolve().parents[2] / "migrations"
DELEGATIONS = "20261230_approval_delegations"
EVIDENCE = "20261230_runner_review_evidence"
LEDGERS = "approval_delegation_ledgers"
GRANTS = "approval_delegation_grants"
RESERVATIONS = "approval_delegation_reservations"
AUDIT = "approval_delegation_audit_logs"
REVIEWS = "runner_review_evidence"
TABLES = {DELEGATIONS: [LEDGERS, GRANTS, RESERVATIONS, AUDIT], EVIDENCE: [REVIEWS]}


def _admin_env(url):
    parts = urlsplit(url)
    database = unquote(parts.path.removeprefix("/"))
    host = unquote(parts.hostname or "").lower().rstrip(".")
    if (
        parts.scheme not in ("postgresql", "postgres")
        or not host
        or "aads-postgres" in host
        or not re.fullmatch(r"[a-zA-Z0-9_]+_test", database)
        or parts.query
        or parts.fragment
    ):
        pytest.fail("Expected a disposable *_test database on a non-production host")
    # Avoid inherited PGHOST, PGSERVICE, PGOPTIONS and other connection overrides.
    return {
        "PATH": os.environ["PATH"],
        "PGHOST": host,
        "PGPORT": str(parts.port or 5432),
        "PGUSER": unquote(parts.username or ""),
        "PGPASSWORD": unquote(parts.password or ""),
        "PGDATABASE": database,
        "PGCONNECT_TIMEOUT": "5",
    }


@pytest.mark.parametrize("url", [
    "postgresql://localhost/aads",
    "postgresql://aads-postgres/disposable_test",
    "postgresql://localhost/disposable_test?host=aads-postgres",
])
def test_refuse_production_target(url):
    with pytest.raises(pytest.fail.Exception, match="disposable"):
        _admin_env(url)


def _psql(env, sql, *, rejected_table=None):
    result = subprocess.run(
        ["psql", "-X", "-w", "-qAt", "-v", "ON_ERROR_STOP=1"],
        env=env, input=sql, capture_output=True, text=True, timeout=60, check=False,
    )
    if rejected_table:
        assert result.returncode == 3, result.stderr
        assert f"VERIFY_FAIL 20261230 public.{rejected_table}:" in result.stderr
    else:
        assert result.returncode == 0, result.stderr
    return result.stdout.strip()


@pytest.fixture
def database():
    url = os.getenv("RUNNER_FINALIZE_TEST_DATABASE_URL")
    if not url:
        pytest.skip("RUNNER_FINALIZE_TEST_DATABASE_URL 미설정")
    admin = _admin_env(url)
    version = int(_psql(admin, "SHOW server_version_num;"))
    if version // 10000 != 15:
        pytest.fail("PostgreSQL 15 required")
    name = f"migration_{uuid4().hex}_test"
    _psql(admin, f"CREATE DATABASE {name} TEMPLATE template0;")
    try:
        env = dict(admin, PGDATABASE=name)
        _psql(env, """
            CREATE TABLE public.tenants (id uuid PRIMARY KEY);
            CREATE TABLE public.code_reviews (id uuid PRIMARY KEY);
            CREATE TABLE public.schema_migrations (filename text PRIMARY KEY, sha256 text NOT NULL);
        """)
        yield env
    finally:
        _psql(admin, f"DROP DATABASE {name} WITH (FORCE);")


def _apply(env, migration, *, change="", path="public", rejected_table=None):
    forward = (MIGRATIONS / f"{migration}.sql").read_bytes()
    verify = (MIGRATIONS / f"{migration}.verify.sql").read_text()
    digest = hashlib.sha256(forward).hexdigest()
    _psql(env, f"""
        BEGIN;
        SET LOCAL search_path = public;
        {forward.decode()}
        {change}
        INSERT INTO public.schema_migrations VALUES ('migrations/{migration}.sql', '{digest}');
        SET LOCAL search_path = {path};
        {verify}
        COMMIT;
    """, rejected_table=rejected_table)


def _assert_persisted(env, tables, filenames):
    # A new connection observes only committed relations and migration rows.
    actual = _psql(env, """
        SELECT relname FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relkind = 'r';
        SELECT filename FROM public.schema_migrations;
    """)
    assert sorted(actual.splitlines()) == sorted([
        "tenants", "code_reviews", "schema_migrations", *tables, *filenames,
    ])


@pytest.mark.parametrize("migration", TABLES)
@pytest.mark.parametrize("path", ["public", "shadow, pg_catalog"])
def test_commit_exact_definitions(database, migration, path):
    if path.startswith("shadow"):
        _psql(database, """
            CREATE SCHEMA shadow;
            CREATE TABLE shadow.tenants (id uuid);
            CREATE TABLE shadow.code_reviews (id uuid);
            CREATE TABLE shadow.approval_delegation_grants (id uuid);
            CREATE TABLE shadow.runner_review_evidence (id uuid);
        """)
    _apply(database, migration, path=path)
    _assert_persisted(database, TABLES[migration], [f"migrations/{migration}.sql"])


@pytest.mark.parametrize("table, change", [
    (LEDGERS, "ALTER TABLE approval_delegation_ledgers ALTER COLUMN paused DROP NOT NULL"),
    (LEDGERS, "ALTER TABLE approval_delegation_ledgers ALTER COLUMN paused SET DEFAULT true"),
    (LEDGERS, "ALTER TABLE approval_delegation_ledgers DROP COLUMN updated_at"),
    (LEDGERS, "ALTER TABLE approval_delegation_ledgers ADD COLUMN extra text"),
    (LEDGERS, "ALTER TABLE approval_delegation_ledgers DROP CONSTRAINT approval_delegation_ledgers_pkey"),
    (GRANTS, "ALTER TABLE approval_delegation_grants ALTER COLUMN cost_limit_usd TYPE numeric(12,3)"),
    (GRANTS, "ALTER TABLE approval_delegation_grants ALTER COLUMN models TYPE varchar[]"),
    (GRANTS, """
        ALTER TABLE approval_delegation_grants DROP CONSTRAINT approval_delegation_grants_retry_limit_check,
            ADD CHECK (retry_limit BETWEEN 0 AND 11)
    """),
    (GRANTS, """
        DROP INDEX idx_approval_delegation_grants_active;
        CREATE INDEX idx_approval_delegation_grants_active
            ON approval_delegation_grants (tenant_id, project_key, created_at DESC) WHERE revoked_at IS NOT NULL
    """),
    (RESERVATIONS, "ALTER TABLE approval_delegation_reservations DROP CONSTRAINT approval_delegation_reservations_grant_id_fkey"),
    (RESERVATIONS, "ALTER TABLE approval_delegation_reservations DROP CONSTRAINT approval_delegation_reservations_tenant_id_idempotency_key_key"),
    (RESERVATIONS, """
        DROP INDEX idx_approval_delegation_reservations_grant_status;
        CREATE INDEX idx_approval_delegation_reservations_grant_status
            ON approval_delegation_reservations (grant_id, tenant_id, status)
    """),
    (RESERVATIONS, """
        DROP INDEX uq_approval_delegation_single_reference;
        CREATE INDEX uq_approval_delegation_single_reference
            ON approval_delegation_reservations (tenant_id, secret_change_id)
            WHERE secret_change_id IS NOT NULL AND status IN ('reserved', 'consumed')
    """),
    (AUDIT, """
        DROP INDEX idx_approval_delegation_audit_tenant_created;
        CREATE INDEX idx_approval_delegation_audit_tenant_created
            ON approval_delegation_audit_logs (tenant_id, created_at)
    """),
    (AUDIT, """
        ALTER TABLE approval_delegation_audit_logs DROP CONSTRAINT approval_delegation_audit_logs_actor_check,
            ADD CHECK (length(btrim(actor)) > 0) NOT VALID
    """),
    (AUDIT, "ALTER TABLE approval_delegation_audit_logs ADD CHECK (length(btrim(actor)) > 0)"),
    (REVIEWS, "ALTER TABLE runner_review_evidence DROP CONSTRAINT runner_review_evidence_review_id_key"),
    (REVIEWS, "ALTER TABLE runner_review_evidence DROP CONSTRAINT runner_review_evidence_review_id_fkey"),
    (REVIEWS, """
        ALTER TABLE runner_review_evidence DROP CONSTRAINT runner_review_evidence_review_id_fkey,
            ADD FOREIGN KEY (review_id) REFERENCES code_reviews(id) ON DELETE CASCADE ON UPDATE CASCADE
    """),
    (REVIEWS, "CREATE INDEX unexpected ON runner_review_evidence (job_id)"),
])
def test_drift_rolls_back_tables_and_history(database, table, change):
    migration = EVIDENCE if table == REVIEWS else DELEGATIONS
    _apply(database, migration, change=change + ";", rejected_table=table)
    _assert_persisted(database, [], [])


@pytest.mark.parametrize("migration, table", [(DELEGATIONS, LEDGERS), (EVIDENCE, REVIEWS)])
def test_preexisting_table_survives_rejection(database, migration, table):
    _psql(database, f"""
        CREATE TABLE public.{table} (marker text);
        INSERT INTO public.{table} VALUES ('original');
    """)
    _apply(database, migration, rejected_table=table)
    _assert_persisted(database, [table], [])
    assert _psql(database, f"SELECT * FROM public.{table};") == "original"
