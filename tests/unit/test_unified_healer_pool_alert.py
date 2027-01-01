from app.core import db_pool
from app.services import unified_healer


class FakeConnection:
    def __init__(self, existing=False, fail_insert=False):
        self.existing = existing
        self.fail_insert = fail_insert
        self.pool_writes = []

    async def fetchrow(self, query, *args):
        if "db_pool_high" in query and "acknowledged = false" in query:
            return {"id": 7} if self.existing else None
        raise AssertionError(f"unexpected fetchrow: {query}")

    async def execute(self, query, *args):
        if "db_pool_high" not in query:
            return "UPDATE 0"
        self.pool_writes.append((query, args))
        if self.fail_insert and "INSERT INTO alert_history" in query:
            raise RuntimeError("insert failed")
        return "UPDATE 1"


async def _run(monkeypatch, conn, stats):
    monkeypatch.setattr(db_pool, "get_pool_stats", lambda: stats)
    await unified_healer._phase3_alert_auto_acknowledge(conn)


async def test_high_usage_inserts_titled_alert(monkeypatch):
    conn = FakeConnection()

    await _run(monkeypatch, conn, {"available": True, "usage_pct": 85, "used": 17, "max_size": 20})

    inserts = [(query, args) for query, args in conn.pool_writes if "INSERT INTO alert_history" in query]
    assert len(inserts) == 1
    query, args = inserts[0]
    assert "title" in query
    assert args and "DB 커넥션 풀 사용률 85% (17/20)" in args
    assert args[-1] == "DB 연결 풀 사용률 높음"


async def test_existing_unacknowledged_alert_updates_message_only(monkeypatch):
    conn = FakeConnection(existing=True)

    await _run(monkeypatch, conn, {"available": True, "usage_pct": 85, "used": 17, "max_size": 20})

    inserts = [query for query, _ in conn.pool_writes if "INSERT INTO alert_history" in query]
    updates = [(query, args) for query, args in conn.pool_writes if "UPDATE alert_history" in query]
    assert len(inserts) == 0
    assert len(updates) == 1
    assert "message" in updates[0][0]
    assert updates[0][1] == ("DB 커넥션 풀 사용률 85% (17/20)", 7)


async def test_low_usage_resolves_and_middle_usage_does_not_write(monkeypatch):
    low_conn = FakeConnection(existing=True)
    await _run(monkeypatch, low_conn, {"available": True, "usage_pct": 69, "used": 13, "max_size": 20})
    low_updates = [(q, a) for q, a in low_conn.pool_writes if "UPDATE alert_history" in q]
    assert len(low_updates) == 1
    assert "acknowledged = true" in low_updates[0][0]

    middle_conn = FakeConnection(existing=True)
    await _run(monkeypatch, middle_conn, {"available": True, "usage_pct": 75, "used": 15, "max_size": 20})
    assert middle_conn.pool_writes == []


async def test_unavailable_stats_do_not_write(monkeypatch):
    conn = FakeConnection()

    await _run(monkeypatch, conn, {"available": False})

    assert conn.pool_writes == []


async def test_insert_failure_is_warning_and_does_not_escape(monkeypatch):
    conn = FakeConnection(fail_insert=True)
    warnings = []

    class Logger:
        def warning(self, event, **fields):
            warnings.append((event, fields))

        def debug(self, *args, **kwargs):
            raise AssertionError("pool error must not be debug logged")

    monkeypatch.setattr(unified_healer, "logger", Logger())

    await _run(monkeypatch, conn, {"available": True, "usage_pct": 85, "used": 17, "max_size": 20})

    assert warnings[-1] == ("pool_check_error", {"error_type": "RuntimeError"})
