"""보관 이동의 스위치·NULL·선행 보호·rejected 제외를 DB 접속 없이 검증한다."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

import pytest

from app.core import db_pool
from app.services import pipeline_cleanup

_ENV_NAMES = ("PIPELINE_ARCHIVE_ENABLED", "PIPELINE_ARCHIVE_AFTER_DAYS", "PIPELINE_ARCHIVE_BATCH_LIMIT")


class _Conn:
    def __init__(self):
        self.executed: list[tuple] = []
        self.counted: list[tuple] = []

    async def execute(self, sql, *args):
        self.executed.append((sql, args))
        return "INSERT 0 3"

    async def fetchval(self, sql, *args):
        self.counted.append((sql, args))
        return 7


@pytest.fixture
def conn(monkeypatch):
    fake = _Conn()

    class _Pool:
        @asynccontextmanager
        async def acquire(self):
            yield fake

    monkeypatch.setattr(db_pool, "get_pool", lambda: _Pool())
    for name in _ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    return fake


@pytest.mark.parametrize("value", [None, "", "0", "false", "off"])
def test_disabled_switch_only_counts(conn, monkeypatch, value):
    if value is not None:
        monkeypatch.setenv("PIPELINE_ARCHIVE_ENABLED", value)

    result = asyncio.run(pipeline_cleanup.cleanup_stale_jobs())

    assert result == {"deleted": 0, "archived": 0, "candidates": 7}
    assert conn.executed == []
    sql, args = conn.counted[0]
    assert sql.lstrip().startswith("SELECT count(*)")
    assert "DELETE" not in sql and "INSERT" not in sql
    assert args[1] == 30


def test_enabled_move_sql_has_every_guard(conn, monkeypatch):
    monkeypatch.setenv("PIPELINE_ARCHIVE_ENABLED", "1")

    result = asyncio.run(pipeline_cleanup.cleanup_stale_jobs())

    assert result == {"deleted": 3, "archived": 3}
    sql, args = conn.executed[0]
    assert "COALESCE(to_jsonb(" in sql and "'null'::jsonb)" in sql
    assert "child.depends_on = p.job_id" in sql
    assert "child.status <> ALL($3::text[])" in sql
    assert "make_interval(days => $2::int)" in sql
    assert "LIMIT $4" in sql
    assert "INTERVAL '1 hour'" not in sql
    move_statuses, days, terminal_statuses, limit = args[:4]
    assert set(move_statuses) == {"done", "error", "cancelled", "rejected_done"}
    assert terminal_statuses == list(pipeline_cleanup._TERMINAL_STATUSES)
    assert (days, limit) == (30, 200)


def test_days_and_limit_come_from_env(conn, monkeypatch):
    monkeypatch.setenv("PIPELINE_ARCHIVE_ENABLED", "1")
    monkeypatch.setenv("PIPELINE_ARCHIVE_AFTER_DAYS", "90")
    monkeypatch.setenv("PIPELINE_ARCHIVE_BATCH_LIMIT", "50")

    asyncio.run(pipeline_cleanup.cleanup_stale_jobs())

    args = conn.executed[0][1]
    assert (args[1], args[3]) == (90, 50)


@pytest.mark.parametrize("value", ["0", "-1", "abc", ""])
def test_invalid_days_and_limit_fall_back_to_defaults(conn, monkeypatch, value):
    monkeypatch.setenv("PIPELINE_ARCHIVE_ENABLED", "1")
    monkeypatch.setenv("PIPELINE_ARCHIVE_AFTER_DAYS", value)
    monkeypatch.setenv("PIPELINE_ARCHIVE_BATCH_LIMIT", value)

    asyncio.run(pipeline_cleanup.cleanup_stale_jobs())

    args = conn.executed[0][1]
    assert (args[1], args[3]) == (30, 200)
