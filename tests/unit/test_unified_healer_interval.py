from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services import unified_healer


NOW = datetime(2026, 12, 7, tzinfo=timezone.utc)


class FixedDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW


def service(service_id, last_check, interval, check_type="http_health"):
    return {
        "id": service_id, "server": "contabo14", "service_name": f"svc-{service_id}",
        "check_type": check_type, "check_target": "true", "timeout": 5,
        "auto_recovery_command": "recover", "consecutive_failures": 4,
        "enabled": True, "last_check": last_check, "check_interval": interval,
    }


@pytest.mark.parametrize(("last_check", "interval", "due"), [
    (NOW - timedelta(seconds=299), 300, False),
    (NOW - timedelta(seconds=300), 300, True),
    (None, 300, True),
    (NOW, None, True),
    (NOW, 0, True),
    (NOW, -1, True),
])
async def test_interval_controls_individual_probe(monkeypatch, last_check, interval, due):
    row = service(1, last_check, interval)
    conn = SimpleNamespace(fetch=AsyncMock(return_value=[row]), execute=AsyncMock())
    check = AsyncMock(return_value="fail")
    recovery = AsyncMock()
    monkeypatch.setattr(unified_healer, "datetime", FixedDatetime)
    monkeypatch.setattr(unified_healer, "_check_service", check)
    monkeypatch.setattr(unified_healer, "_try_service_recovery", recovery)

    await unified_healer._phase1_service_check(conn)

    query = conn.fetch.await_args.args[0]
    assert "check_interval" in query and "last_check" in query
    assert check.await_count == int(due)
    assert conn.execute.await_count == int(due)
    assert recovery.await_count == int(due)
    if due:
        assert conn.execute.await_args.args[1:] == (1, 5)
        assert "last_check=NOW()" in conn.execute.await_args.args[0]
    else:
        assert row["consecutive_failures"] == 4


async def test_batch_contains_only_due_services(monkeypatch):
    rows = [
        service(1, NOW - timedelta(seconds=300), 300, "ssh_command"),
        service(2, NOW - timedelta(seconds=299), 300, "ssh_command"),
        service(3, None, 300, "ssh_command"),
    ]
    conn = SimpleNamespace(fetch=AsyncMock(return_value=rows), execute=AsyncMock())
    batch = AsyncMock(return_value={1: "ok", 3: "ok"})
    individual = AsyncMock()
    monkeypatch.setattr(unified_healer, "datetime", FixedDatetime)
    monkeypatch.setattr(unified_healer, "_check_ssh_batch", batch)
    monkeypatch.setattr(unified_healer, "_check_service", individual)

    await unified_healer._phase1_service_check(conn)

    batch.assert_awaited_once_with("contabo14", [(1, "true"), (3, "true")])
    individual.assert_not_awaited()
    assert [call.args[1] for call in conn.execute.await_args_list] == [1, 3]
    assert rows[1]["consecutive_failures"] == 4
