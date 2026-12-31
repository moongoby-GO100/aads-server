"""관리자 날짜 처리 창에서 쓰는 근태 수정과 월 확정의 연동."""
import json
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.api import obys_workspaces as ws
from app.services.obys_attendance_month_close import month_status
from tests.unit.test_obys_attendance_api import BUSINESS, USER, FakeAttendanceDB, FakeConnection, _payload


NOW = datetime(2026, 3, 1, 12, tzinfo=ws._KST)
YESTERDAY = NOW.date() - timedelta(days=1)
BIZ = BUSINESS["id"]


class DayConnection(FakeConnection):
    async def fetch(self, sql, *args):
        if "FROM obys_attendance_month_closes" in sql:
            return []
        return await super().fetch(sql, *args)

    async def fetchval(self, sql, *args):
        if "FROM obys_attendance_corrections" in sql:
            return 0
        return await super().fetchval(sql, *args)

    async def fetchrow(self, sql, *args):
        if "AS open_records" in sql:
            assert "check_in_at IS NOT NULL AND check_out_at IS NULL" in sql
            rows = [row for row in self.db.rows.values() if args[1] <= row["work_date"] < args[2]]
            return dict(records=len(rows), unapproved_records=len(rows),
                        open_records=sum(row["check_in_at"] is not None and row["check_out_at"] is None
                                         for row in rows))
        if sql.lstrip().startswith("UPDATE yeoljeong_attendance_records"):
            assert "check_out_at=$16" in sql
            assert "check_in_at=" not in sql and "_lat=" not in sql and "_lng=" not in sql
        return await super().fetchrow(sql, *args)


@pytest.fixture
def day(monkeypatch):
    conn = DayConnection(FakeAttendanceDB())
    monkeypatch.setattr(ws, "_clock_now", lambda: NOW)
    monkeypatch.setattr(ws, "_business", AsyncMock(return_value=BUSINESS))
    monkeypatch.setattr(ws.upload_svc, "_connect", AsyncMock(return_value=conn))
    payload = ws.AttendanceRecordIn(**_payload(employee_email="staff@x.test", work_date=str(YESTERDAY)))
    row_id = conn.db.seed(business_id=BIZ, **ws._attendance_values(BIZ, payload),
                          check_in_at=NOW - timedelta(hours=26), check_out_at=None, check_in_lat=37.5)
    return conn, conn.db.rows[row_id], payload


@pytest.mark.asyncio
async def test_checkout_unblocks_month(day):
    conn, row, payload = day
    row.update(end_at=row["start_at"], worked_minutes=0)
    before = await month_status(conn, USER["tenant_id"], BIZ, "2026-02")
    assert before["blockers"]["open_records"] == 1 and not before["can_confirm"]
    result = await ws.update_attendance_record(BIZ, row["id"], payload, USER)
    assert row["check_out_at"] == datetime(2026, 2, 28, 18, tzinfo=ws._KST)
    assert "check_out_at" not in result["record"]["raw"]
    after = await month_status(conn, USER["tenant_id"], BIZ, "2026-02")
    assert after["blockers"]["open_records"] == 0 and after["can_confirm"]


@pytest.mark.asyncio
@pytest.mark.parametrize("work_date,start,end,clock,expected", [
    ("2026-03-01", "09:00", "18:00", "open", None),
    ("2026-03-01", "09:00", "11:00", "open", "2026-03-01 11:00"),
    ("2026-03-01", "10:00", "02:00", "open", None),
    ("2026-02-28", "22:00", "06:00", "open", "2026-03-01 06:00"),
    ("2026-02-28", "09:00", "18:00", "closed", "2026-02-28 17:00"),
    ("2026-02-28", "09:00", "18:00", "manual", None),
])
async def test_checkout_evidence(day, work_date, start, end, clock, expected):
    conn, row, payload = day
    payload.work_date, payload.start_at, payload.end_at = work_date, start, end
    row["work_date"] = datetime.fromisoformat(work_date).date()
    row["check_in_at"] = None if clock == "manual" else datetime.fromisoformat(
        f"{work_date} {start}").replace(tzinfo=ws._KST)
    if clock == "closed":
        row["check_out_at"] = datetime(2026, 2, 28, 17, tzinfo=ws._KST)
    original_in, original_out = row["check_in_at"], row["check_out_at"]
    await ws.update_attendance_record(BIZ, row["id"], payload, USER)
    assert row["check_in_at"] == original_in and row["check_in_lat"] == 37.5
    assert row["check_out_at"] == (datetime.fromisoformat(expected).replace(tzinfo=ws._KST) if expected else None)
    details = json.loads(conn.db.audit[-1][-1])
    assert details["check_out_at_before"] == ws._json_value(original_out)
    assert details["check_out_at_after"] == ws._json_value(row["check_out_at"])


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [403, 409])
async def test_locked_writes_leave_clock_open(day, code, monkeypatch):
    conn, row, payload = day
    user = USER
    if code == 403:
        user = {**USER, "current_membership": {**USER["current_membership"], "role": "member"}}
    else:
        monkeypatch.setattr(conn, "fetchval", AsyncMock(return_value="2026-02"))
    with pytest.raises(HTTPException) as exc:
        await ws.update_attendance_record(BIZ, row["id"], payload, user)
    assert exc.value.status_code == code
    assert row["check_out_at"] is None and not conn.db.audit
