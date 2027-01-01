"""출퇴근 누락 판정, 직원별 상태 조회, 자동 출근 및 정정 후 월 확정."""
from datetime import UTC, date, datetime, time, timedelta
from unittest.mock import AsyncMock

import pytest

from app.api import obys_workspaces as ws
from app.services import obys_attendance_corrections as corrections
from app.services.obys_attendance_month_close import month_status
from tests.unit import test_obys_attendance_pwa_gps as gps
from tests.unit.test_obys_attendance_corrections import DB as CorrectionDB

as_user = gps.as_user
client = gps.client
clock = gps.clock
db = gps.db

DAY = date(2026, 9, 30)
NOW = datetime(2026, 9, 30, 10, tzinfo=gps.KST)
BUSINESS = gps.BUSINESS["id"]
EMAIL = gps.EMPLOYEE["email"]


def record(check_in, **changes):
    return {
        "id": "mine", "business_id": BUSINESS, "employee_email": EMAIL, "source": "pwa",
        "work_date": check_in.date(), "start_at": check_in.time(), "check_in_at": check_in,
        "check_out_at": None, "deleted_at": None, "status": "pending", "break_minutes": 15,
        **changes,
    }


def shift(day, kind="work", start=time(9), end=time(18), **changes):
    return {
        "work_date": day, "kind": kind, "start_time": start if kind == "work" else None,
        "end_time": end if kind == "work" else None, "break_minutes": 60 if kind == "work" else 0,
        "branch": "중화점", "business_id": BUSINESS, "employee_email": EMAIL, **changes,
    }


@pytest.mark.parametrize("start,work,limit", [
    (NOW, shift(DAY, start=time(10), end=time(9)), NOW + timedelta(hours=24)),
    (NOW.replace(hour=18), None, NOW + timedelta(hours=22)),
    (NOW.replace(hour=18), shift(DAY, "off"), NOW + timedelta(hours=22)),
    (NOW.replace(hour=22), shift(DAY, start=time(22), end=time(6)), NOW + timedelta(days=1)),
    (NOW.replace(hour=16), shift(DAY, end=time(21)), NOW + timedelta(hours=15)),
])
def test_missed_boundary(start, work, limit):
    assert not ws.clock_missed_checkout(record(start), work, limit - timedelta(minutes=1))
    assert ws.clock_missed_checkout(record(start), work, limit)


def test_missed_uses_kst_day_for_utc_timestamps():
    start = NOW.replace(hour=13)
    row = record(start, check_in_at=start.astimezone(UTC))
    # UTC로는 같은 날이지만 한국에서는 다음 날 03시다.
    assert ws.clock_missed_checkout(row, None, (start + timedelta(hours=14)).astimezone(UTC))


@pytest.mark.parametrize("changes", [
    {"status": "rejected"}, {"source": "manual"}, {"check_in_at": None},
    {"check_out_at": NOW}, {"deleted_at": NOW},
])
def test_excluded_from_missed(changes):
    assert not ws.clock_missed_checkout(record(NOW, **changes), None, NOW + timedelta(days=2))


def state(client):
    response = client.get(f"{gps.BASE}/attendance/clock/state")
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.parametrize("kind", ["work", "off", "leave", None])
def test_state_shifts_and_privacy(client, db, kind):
    tomorrow = DAY + timedelta(days=1)
    db.shifts.extend([
        shift(DAY, employee_email=gps.COWORKER["email"], branch="타인"),
        shift(tomorrow, employee_email=gps.COWORKER["email"], branch="타인"),
        shift(tomorrow, business_id="foreign", branch="타사"),
        shift(tomorrow, deleted_at=NOW), shift(tomorrow, "leave"),
        shift(DAY + timedelta(days=2), branch="다음 근무"), shift(DAY + timedelta(days=3)),
    ])
    if kind:
        db.shifts.append(shift(DAY, kind))
    db.rows["other"] = record(NOW - timedelta(days=2), id="other", employee_email=gps.COWORKER["email"])
    result = state(client)
    today = result["today_shift"]
    assert (today["kind"] if today else None) == kind
    if today:
        assert set(today) == {"kind", "work_date", "start_time", "end_time", "break_minutes", "branch"}
        assert today["work_date"] == DAY.isoformat()
    assert result["next_shift"]["branch"] == "다음 근무"
    assert result["recent"] == result["missed_checkouts"] == []
    assert gps.COWORKER["email"] not in str(result) and "타인" not in str(result)


@pytest.mark.parametrize("outcome", ["withdrawn", "rejected"])
def test_state_missed_and_pending(client, db, outcome):
    prior = NOW - timedelta(days=1)
    db.rows["mine"] = record(prior)
    db.rows["old"] = record(prior - timedelta(days=1), id="old")
    db.shifts.append(shift(prior.date(), end=time(17, 30)))
    request = {"business_id": BUSINESS, "tenant_id": gps.TENANT, "employee_email": EMAIL,
               "record_id": "mine", "status": "pending"}
    db.corrections.extend([request, {**request, "record_id": "old", "employee_email": gps.COWORKER["email"]}])
    result = state(client)
    assert result["open_record"] is result["next_shift"] is None
    assert [r["id"] for r in result["missed_checkouts"]] == ["old"]
    request["status"] = outcome
    result = state(client)
    first, second = result["missed_checkouts"]
    assert [first["id"], second["id"]] == ["mine", "old"]
    assert (first["suggested_end_at"], first["suggested_break_minutes"]) == ("17:30", 60)
    assert (second["suggested_end_at"], second["suggested_break_minutes"]) == (None, 15)
    assert "employee_email" not in first and "suggested_end_at" not in result["recent"][0]


def test_state_limits_missed_to_recent_31(client, db):
    for index in range(1, 33):
        db.rows[str(index)] = record(NOW - timedelta(days=index), id=str(index))
    result = state(client)
    assert [r["id"] for r in result["missed_checkouts"]] == [str(i) for i in range(1, 32)]


def test_entered_checkout_state_suggestion_and_auto_checkin(client, db):
    prior = NOW - timedelta(days=1)
    row = record(prior, start_at=time(10, 20), end_at=time(16), worked_minutes=340, break_minutes=0)
    db.rows["mine"] = row
    work = shift(prior.date(), start=time(10), end=time(14))
    db.shifts.append(work)
    assert ws._clock_checkout_suggestion(row, work) == ("16:00", 0)
    result = state(client)
    assert result["open_record"] is None and result["missed_checkouts"] == []
    assert result["recent"][0]["id"] == "mine"
    gps._consent(client)
    assert gps._punch(client, "check-in", meters=10, trigger="auto_open", branch_id="br-junghwa").status_code == 201


def test_entered_checkout_inside_window_and_live_shift(client, db):
    row = record(NOW - timedelta(hours=1), end_at=time(16), worked_minutes=340)
    db.rows["mine"] = row
    assert state(client)["open_record"] is None
    row.update(end_at=row["start_at"], worked_minutes=0)
    assert state(client)["open_record"]["id"] == "mine"


@pytest.mark.asyncio
async def test_entered_checkout_still_blocks_month_close():
    conn = approval_db(start_at=time(10, 20), end_at=time(16), worked_minutes=340, break_minutes=0)
    result = await month_status(conn, gps.TENANT, BUSINESS, "2026-09")
    assert result["blockers"]["open_records"] == 1 and not result["can_confirm"]


@pytest.mark.parametrize("hour,pending,code", [(5, False, 409), (9, False, 409), (10, False, 201), (5, True, 201)])
def test_overnight_state_and_auto_checkin(client, db, clock, hour, pending, code):
    clock["value"] = NOW.replace(hour=hour)
    db.rows["mine"] = record(NOW - timedelta(hours=12))
    db.shifts.append(shift(db.rows["mine"]["work_date"], start=time(22), end=time(6)))
    if pending:
        db.corrections.append({"business_id": BUSINESS, "tenant_id": gps.TENANT, "employee_email": EMAIL,
                               "record_id": "mine", "status": "pending"})
    result = state(client)
    assert bool(result["open_record"]) == (code == 409)
    assert bool(result["missed_checkouts"]) == (hour == 10)
    gps._consent(client)
    response = gps._punch(client, "check-in", meters=10, trigger="auto_open", branch_id="br-junghwa")
    assert response.status_code == code, response.text
    assert db.rows["mine"]["check_out_at"] is None
    if code == 201:
        current = response.json()["record"]["id"]
        db.corrections.append({"business_id": BUSINESS, "tenant_id": gps.TENANT, "employee_email": EMAIL,
                               "record_id": current, "status": "pending"})
        assert state(client)["open_record"]["id"] == current
        assert gps._punch(client, "check-in", meters=10, trigger="auto_open", branch_id="br-junghwa").status_code == 409


class ApprovalDB(CorrectionDB):
    """월 확정 집계가 승인 UPDATE에 전달된 동일 근태 행을 읽는다."""

    def __init__(self, row, requested):
        super().__init__()
        self.record = row
        self.request.update(original=corrections.snapshot(row), employee_email=row["employee_email"],
                            requested=requested)
        self.execute = self.write

    async def write(self, sql, *args):
        if sql.startswith("UPDATE yeoljeong_attendance_records"):
            assert "check_out_at=COALESCE($9,check_out_at)" in sql and "memo=COALESCE($10,memo)" in sql
            assert args[:2] == (self.record["id"], BUSINESS)
            self.record.update(work_date=args[2], start_at=args[3], end_at=args[4],
                               break_minutes=args[5], worked_minutes=args[6], night_minutes=args[7])
            if args[8] is not None:
                self.record.update(check_out_at=args[8], memo=args[9])

    async def fetchrow(self, sql, *args):
        if "AS open_rows" in sql:
            assert "check_in_at IS NOT NULL AND check_out_at IS NULL" in sql
            row = self.record
            opened = row["check_in_at"] is not None and row["check_out_at"] is None
            return {"records": 1, "open_rows": [row] if opened else None, "unapproved_records": 1}
        result = await super().fetchrow(sql, *args)
        if sql.startswith("UPDATE obys_attendance_corrections"):
            self.request = result
        return result


@pytest.fixture
def approve(monkeypatch):
    async def decide(conn, **edits):
        monkeypatch.setattr(ws.upload_svc, "_connect", AsyncMock(return_value=conn))
        monkeypatch.setattr(ws.upload_svc, "_require_business", AsyncMock())
        monkeypatch.setattr(ws, "_clock_business", AsyncMock())
        monkeypatch.setattr(ws, "_attendance_audit", AsyncMock())
        monkeypatch.setattr(ws, "_recompute_attendance_week", AsyncMock())
        return await corrections.run(
            gps.OWNER, BUSINESS, "approve", correction_id="c",
            payload=corrections.DecisionIn(version=1, reason="시각 확인", **edits))
    return decide


def approval_db(**changes):
    row = record(NOW.replace(hour=10, minute=35), id="r", memo="출근: 매장 안", check_in_lat=37.5,
                 check_in_distance_m=12, check_in_accuracy_m=5, geofence_result="inside")
    row.update(changes)
    return ApprovalDB(row, {"work_date": DAY.isoformat(), "start_at": "09:00", "end_at": "18:00", "break_minutes": 60})


@pytest.mark.asyncio
@pytest.mark.parametrize("edits,expected", [
    ({}, NOW.replace(hour=18)),
    ({"start_at": "09:30", "end_at": "17:30"}, NOW.replace(hour=17, minute=30)),
    ({"start_at": "22:00", "end_at": "06:00"}, NOW.replace(hour=6) + timedelta(days=1)),
    ({"work_date": "2026-09-29", "start_at": "22:00", "end_at": "11:00"}, NOW.replace(hour=11)),
])
async def test_approval_releases_month_close(approve, edits, expected):
    conn = approval_db()
    original = conn.record.copy()
    before = await month_status(conn, gps.TENANT, BUSINESS, "2026-09")
    assert before["blockers"]["open_records"] == 1 and not before["can_confirm"]
    result = await approve(conn, **edits)
    assert result["status"] == "approved" and conn.committed
    assert conn.record["check_out_at"] == expected
    assert conn.record["work_date"].isoformat() == edits.get("work_date", DAY.isoformat())
    assert conn.record["memo"] == "출근: 매장 안 / 퇴근 시각은 정정 승인으로 입력"
    for key in ("check_in_at", "check_in_lat", "check_in_distance_m", "check_in_accuracy_m",
                "geofence_result", "status"):
        assert conn.record[key] == original[key]
    after = await month_status(conn, gps.TENANT, BUSINESS, "2026-09")
    assert after["blockers"]["open_records"] == 0 and after["can_confirm"]


@pytest.mark.asyncio
async def test_approval_preserves_marker_in_long_memo(approve):
    conn = approval_db(memo="가" * 500)
    await approve(conn)
    assert len(conn.record["memo"]) == 500
    assert conn.record["memo"].endswith(" / 퇴근 시각은 정정 승인으로 입력")


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [{"check_out_at": NOW.replace(hour=19)}, {"check_in_at": None, "source": "manual"}])
async def test_approval_keeps_existing_checkout_or_manual(approve, changes):
    conn = approval_db(**changes)
    before = conn.record.copy()
    await approve(conn)
    assert conn.record["check_out_at"] == before["check_out_at"]
    assert conn.record["memo"] == before["memo"]


@pytest.mark.asyncio
async def test_approval_accepts_end_before_actual_checkin(approve):
    check_in = NOW.replace(hour=16, minute=5)
    conn = approval_db(check_in_at=check_in)
    result = await approve(conn, start_at="10:00", end_at="16:00", break_minutes=0)
    assert result["status"] == "approved" and conn.committed
    assert conn.record["check_in_at"] == check_in
    assert conn.record["check_out_at"] == NOW.replace(hour=16)
    assert conn.record["worked_minutes"] == 360
    after = await month_status(conn, gps.TENANT, BUSINESS, "2026-09")
    assert after["blockers"]["open_records"] == 0
    judgment = ws.attendance_schedule_judgment(shift(DAY, start=time(10), end=time(16)), [conn.record], now=NOW)
    assert "퇴근누락" not in judgment["labels"]
    assert judgment["basis"]["clock_basis"] == "corrected_wall_clock"
    assert judgment["basis"]["actual_worked_minutes"] == 360
