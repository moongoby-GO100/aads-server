"""근무표 없는 승인 직원의 수동 처리와 퇴사일 경계 회귀 검증."""
from datetime import timedelta, time

import pytest
from fastapi import HTTPException
from app.api import obys_workspaces as api
from tests.unit.test_obys_absence_server_judgment import FakeDb, A, DAY, USER, sched, _audit_to_db


async def apply(db, action, last=None, email=A):
    try:
        return await api.apply_attendance_absence(db, "biz", USER, email, DAY, action, last)
    finally:
        while db.held:
            db.held.pop().release()


@pytest.mark.asyncio
async def test_roster_without_schedule_mark_present():
    db = FakeDb([], [], roster=[A])
    await apply(db, "mark-present")
    await apply(db, "mark-present")
    row, = db.live(A, DAY)
    assert (row["start_at"], row["end_at"], row["status"]) == (time(9), time(18), "approved")


@pytest.mark.asyncio
async def test_roster_without_schedule_mark_absent():
    db = FakeDb([], [], roster=[A])
    await apply(db, "mark-absent")
    await apply(db, "mark-absent")
    row, = db.live(A, DAY)
    assert row["status"] == "rejected" and row["worked_minutes"] == 0


@pytest.mark.asyncio
async def test_roster_without_schedule_restore_present_is_idempotent():
    db = FakeDb([], [], roster=[A])
    await apply(db, "mark-absent")
    await apply(db, "restore-present")
    await apply(db, "restore-present")
    row, = db.live(A, DAY)
    assert (row["start_at"], row["end_at"], row["status"]) == (time(9), time(18), "approved")
    assert row["worked_minutes"] == 540


@pytest.mark.asyncio
async def test_unknown_employee_404():
    with pytest.raises(HTTPException) as exc:
        await apply(FakeDb([], []), "mark-present")
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_scheduled_day_after_last_work_date_preserves_processing():
    db = FakeDb([], [sched(A)])
    await apply(db, "mark-present", DAY-timedelta(days=1))
    assert db.live(A, DAY)[0]["status"] == "approved"


@pytest.mark.asyncio
@pytest.mark.parametrize("action", api.ABSENCE_ACTIONS)
async def test_unscheduled_day_after_last_work_date_400(action):
    db = FakeDb([], [], roster=[A])
    with pytest.raises(HTTPException) as exc:
        await apply(db, action, DAY-timedelta(days=1))
    assert exc.value.status_code == 400
    assert exc.value.detail == "마지막 근무일 이후에는 처리할 수 없습니다"
    assert db.records == []
