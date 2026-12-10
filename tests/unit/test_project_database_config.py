import asyncio
import sys
import types
from contextlib import asynccontextmanager

import pytest

from app.api import ceo_chat_tools_db
from app.services.server_registry import get_server_host


def test_kis_db_host_legacy_ip_is_remapped(monkeypatch):
    monkeypatch.setenv("KIS_DB_HOST", "211.188.51.113")
    monkeypatch.setenv("KIS_DB_NAME", "kisautotrade")
    monkeypatch.setenv("KIS_DB_USER", "kis_admin")
    monkeypatch.setenv("KIS_DB_PASSWORD", "dummy")

    config = ceo_chat_tools_db._get_project_db_config("KIS")

    assert config is not None
    assert config["host"] == get_server_host("contabo14")


def test_go100_uses_kis_db_host_alias(monkeypatch):
    monkeypatch.setenv("KIS_DB_HOST", "211.188.51.113")
    monkeypatch.setenv("KIS_DB_NAME", "kisautotrade")
    monkeypatch.setenv("KIS_DB_USER", "kis_admin")
    monkeypatch.setenv("KIS_DB_PASSWORD", "dummy")

    config = ceo_chat_tools_db._get_project_db_config("GO100")

    assert config is not None
    assert config["host"] == get_server_host("contabo14")


def _set_aads_env(monkeypatch, host="postgres", port="5432"):
    monkeypatch.setenv("AADS_DB_HOST", host)
    monkeypatch.setenv("AADS_DB_PORT", port)
    monkeypatch.setenv("AADS_DB_NAME", "aads")
    monkeypatch.setenv("AADS_DB_USER", "u")
    monkeypatch.setenv("AADS_DB_PASSWORD", "p")


def test_aads_host_prefers_database_url(monkeypatch):
    _set_aads_env(monkeypatch)
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@aads-postgres:5432/aads")

    config = ceo_chat_tools_db._get_project_db_config("AADS")

    assert config is not None
    assert config["host"] == "aads-postgres"
    assert config["port"] == "5432"
    assert config["database"] == "aads"


def test_aads_database_url_port_overrides_env_port(monkeypatch):
    _set_aads_env(monkeypatch, port="5432")
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@aads-postgres:6543/aads")

    config = ceo_chat_tools_db._get_project_db_config("AADS")

    assert config["host"] == "aads-postgres"
    assert config["port"] == "6543"


def test_aads_without_database_url_keeps_env_host(monkeypatch):
    _set_aads_env(monkeypatch)
    monkeypatch.delenv("DATABASE_URL", raising=False)

    config = ceo_chat_tools_db._get_project_db_config("AADS")

    assert config["host"] == "postgres"


def test_aads_unparseable_database_url_keeps_env_host(monkeypatch):
    _set_aads_env(monkeypatch)
    monkeypatch.setenv("DATABASE_URL", "not-a-url")

    config = ceo_chat_tools_db._get_project_db_config("AADS")

    assert config["host"] == "postgres"


def test_go100_ignores_database_url(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@aads-postgres:5432/aads")
    monkeypatch.setenv("GO100_DB_HOST", "10.0.0.5")
    monkeypatch.setenv("GO100_DB_PORT", "5433")
    monkeypatch.setenv("GO100_DB_NAME", "go100")
    monkeypatch.setenv("GO100_DB_USER", "u")
    monkeypatch.setenv("GO100_DB_PASSWORD", "p")

    config = ceo_chat_tools_db._get_project_db_config("GO100")

    assert config["host"] == "10.0.0.5"
    assert config["port"] == "5433"

def _history_env(monkeypatch):
    for key, value in {"NAME": "go100_history", "USER": "hist_user", "PASSWORD": "dummy"}.items():
        monkeypatch.setenv(f"GO100_HIST_DB_{key}", value)
    monkeypatch.setenv("GO100_DB_NAME", "kisautotrade")
    monkeypatch.setenv("GO100_DB_USER", "main_user")
    monkeypatch.setenv("GO100_DB_PASSWORD", "dummy")


@pytest.mark.parametrize("project", ["GO100", "KIS"])
def test_history_routing_and_database(monkeypatch, project):
    _history_env(monkeypatch)
    targets = []

    async def query(target, q, tenant_id=None):
        targets.append(target)
        return [{"value": 1}]

    monkeypatch.setattr(ceo_chat_tools_db, "_query_postgresql", query)
    result = asyncio.run(ceo_chat_tools_db.query_project_database(project, "SELECT 1", db_name="go100_history"))
    assert targets == ["GO100_HIST"]
    assert result["database"] == "go100_history"


def test_history_configuration_and_tunnel_are_isolated(monkeypatch):
    _history_env(monkeypatch)
    monkeypatch.setenv("SSH_HOST", "wrong-host")
    monkeypatch.setenv("SSH_PORT", "9999")
    monkeypatch.setenv("GO100_HIST_DB_HOST", "wrong-db")
    tunnel = ceo_chat_tools_db._SSH_TUNNEL_PROJECTS["GO100_HIST"]
    assert tunnel == {"ssh_host": get_server_host("contabo92"), "ssh_port": ceo_chat_tools_db.get_server_ssh_port("contabo92"), "ssh_user": "root", "ssh_key": "/root/.ssh/id_ed25519", "remote_host": "127.0.0.1", "remote_port": 5432}
    assert ceo_chat_tools_db._get_project_db_config("GO100_HIST")["host"] == "127.0.0.1"
    assert ceo_chat_tools_db._ssh_tunnel_pool_key(tunnel) != ceo_chat_tools_db._ssh_tunnel_pool_key({**tunnel, "ssh_host": get_server_host("contabo14")})
    for field in ("NAME", "USER", "PASSWORD"):
        with monkeypatch.context() as m:
            m.delenv(f"GO100_HIST_DB_{field}")
            assert ceo_chat_tools_db._get_project_db_config("GO100_HIST") is None
            result = asyncio.run(ceo_chat_tools_db.query_project_database("KIS", "SELECT 1", db_name="go100_history"))
            assert "설정 없음" in result["error"]


def test_database_list_shows_unconfigured_history(monkeypatch):
    for field in ("NAME", "USER", "PASSWORD"):
        monkeypatch.delenv(f"GO100_HIST_DB_{field}", raising=False)
    monkeypatch.setattr(ceo_chat_tools_db, "_SUPPORTED_PROJECTS", ())
    result = asyncio.run(ceo_chat_tools_db.list_project_databases())
    assert result["GO100_HIST"]["status"] == "not_configured"
    assert result["GO100_HIST"]["usage"] == "project=GO100, db_name=go100_history"
    assert result["GO100_HIST"]["ssh_host"] == get_server_host("contabo92")


def test_history_rejects_mismatched_database_name(monkeypatch):
    _history_env(monkeypatch)
    monkeypatch.setenv("GO100_HIST_DB_NAME", "other_database")
    assert ceo_chat_tools_db._get_project_db_config("GO100_HIST") is None
    async def unexpected_query(*args, **kwargs):
        pytest.fail("mismatched history DB must not be queried")
    monkeypatch.setattr(ceo_chat_tools_db, "_query_postgresql", unexpected_query)
    result = asyncio.run(ceo_chat_tools_db.query_project_database("GO100", "SELECT 1", db_name="go100_history"))
    assert "불일치" in result["error"]


def test_pool_and_tunnel_target_are_separate(monkeypatch):
    _history_env(monkeypatch)
    db = ceo_chat_tools_db
    pools, tunnels = [], []

    async def create_pool(dsn, **kwargs):
        pool = types.SimpleNamespace(_closed=False, dsn=dsn)
        pools.append(pool)
        return pool

    monkeypatch.setitem(sys.modules, "asyncpg", types.SimpleNamespace(create_pool=create_pool))
    monkeypatch.setattr(db, "_pg_pools", {})
    monkeypatch.setattr(db, "_ensure_ssh_tunnel", lambda target: tunnels.append(target) or 12345)
    async def run_sync(func, *args):
        return func(*args)
    monkeypatch.setattr(db.asyncio, "to_thread", run_sync)
    async def run():
        main = await db._get_pg_pool("GO100")
        history = await db._get_pg_pool("GO100_HIST")
        assert main is not history
        assert db._pg_pools == {"GO100": main, "GO100_HIST": history}
        assert "@127.0.0.1:12345/go100_history" in history.dsn
    asyncio.run(run())
    assert tunnels == ["GO100_HIST"]


@pytest.mark.parametrize("name", [None, "", "kisautotrade", "unsupported"])
def test_postgresql_database_name_validation(monkeypatch, name):
    _history_env(monkeypatch)
    calls = []
    async def query(target, q, tenant_id=None):
        calls.append(target)
        return []
    monkeypatch.setattr(ceo_chat_tools_db, "_query_postgresql", query)
    result = asyncio.run(ceo_chat_tools_db.query_project_database("GO100", "SELECT 1", db_name=name))
    if name == "unsupported":
        assert "지원 DB 목록" in result["error"] and "go100_history" in result["error"]
        assert not calls
    else:
        assert calls == ["GO100"]


@pytest.mark.parametrize("sql", ["SET x = 1", "COPY t TO PROGRAM 'cmd'", "DO $$ BEGIN END $$", "INSERT INTO t VALUES (1)", "UPDATE t SET x=1", "DELETE FROM t", "WITH x AS (DELETE FROM t RETURNING *) SELECT * FROM x", "SELECT 1; SELECT 2", r"SELECT 1 \g"])
def test_history_rejects_unsafe_sql(monkeypatch, sql):
    _history_env(monkeypatch)
    result = asyncio.run(ceo_chat_tools_db.query_project_database("GO100", sql, db_name="go100_history"))
    assert "error" in result


@pytest.mark.parametrize("sql", ["WITH x AS (SELECT 1 AS n) SELECT * FROM x", "SELECT count(*) FROM t WHERE name = 'hello > world' AND n <> 2 AND n > 1 AND n <= 5"])
def test_history_accepts_read_queries(monkeypatch, sql):
    _history_env(monkeypatch)
    async def query(target, q, tenant_id=None):
        assert target == "GO100_HIST"
        return []
    monkeypatch.setattr(ceo_chat_tools_db, "_query_postgresql", query)
    result = asyncio.run(ceo_chat_tools_db.query_project_database("GO100", sql, db_name="go100_history"))
    assert "error" not in result


def test_postgresql_transaction_is_readonly(monkeypatch):
    db = ceo_chat_tools_db
    class Conn:
        def transaction(self, **kwargs):
            assert kwargs == {"readonly": True}
            return self
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def execute(self, *args): pass
        async def fetch(self, *args, **kwargs): return []
    conn = Conn()
    class Pool:
        _closed = False
        def acquire(self, **kwargs): return conn
    @asynccontextmanager
    async def borrow(project):
        yield Pool()
    monkeypatch.setattr(db, "_borrow_pg_pool", borrow)
    assert asyncio.run(db._query_postgresql("GO100", "SELECT 1", tenant_id="1")) == []
