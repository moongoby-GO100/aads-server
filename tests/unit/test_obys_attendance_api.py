"""근태 CRUD API — 서버 저장·서버 계산·테넌트 스코프·soft delete.

운영 스키마(2026-09-30 진아서버 조회)를 흉내 낸 메모리 DB 로 라우터를 HTTP 로 부른다.
UNIQUE (employee_email, work_date, start_at) 와 deleted_at soft delete 를 그대로 재현한다.
"""
from __future__ import annotations

from copy import deepcopy
import itertools
import re
from contextlib import asynccontextmanager
from datetime import date, datetime, time, timezone
from pathlib import Path

import asyncpg
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.api import obys_workspaces as api
from app.auth import get_current_user


USER = {
    "tenant_id": "d1695f15-6b68-4929-bc8d-646827363ff9", "email": "owner@example.com",
    "current_membership": {"tenant_id": "d1695f15-6b68-4929-bc8d-646827363ff9",
                           "status": "active", "role": "owner"},
}
BUSINESS = {"id": "biz-lylon-e2e", "name": "주식회사 라일론"}
OTHER_BUSINESS_ID = "biz-other-tenant"
BASE = f"/api/v1/workspaces/{BUSINESS['id']}/attendance/records"
COLUMNS = api.ATTENDANCE_COLUMNS.split(",")


class FakeAttendanceDB:
    def __init__(self):
        self.rows: dict[str, dict] = {}
        self.audit: list[tuple] = []
        self.weekly: dict[tuple, dict] = {}
        self.list_args: list[tuple] = []
        self._ids = itertools.count(1)

    def _project(self, row):
        return {key: row[key] for key in COLUMNS}

    def _conflict(self, email, work_date, start_at, exclude_id=None):
        return next((row for row in self.rows.values()
                     if row["id"] != exclude_id and row["employee_email"] == email
                     and row["work_date"] == work_date and row["start_at"] == start_at), None)

    def seed(self, **values):
        row_id = f"att-seed{next(self._ids)}"
        now = datetime.now(timezone.utc)
        self.rows[row_id] = {"id": row_id, "hourly_wage": 0, "memo": "", "created_at": now,
                             "updated_at": now, "deleted_at": None, **values}
        return row_id


class FakeConnection:
    def __init__(self, db: FakeAttendanceDB):
        self.db = db
        self.closed = False

    @asynccontextmanager
    async def transaction(self):
        yield

    async def close(self):
        self.closed = True

    async def execute(self, sql, *args):
        if "pg_advisory_xact_lock" in sql:
            return None
        if "INSERT INTO yeoljeong_attendance_weekly" in sql:
            email, business_id, week_start, worked, flag = args
            assert "ON CONFLICT (employee_email,business_id,week_start)" in sql
            row = self.db.weekly.setdefault((email, business_id, week_start), {
                "employee_email": email, "business_id": business_id, "week_start": week_start,
                "weekly_holiday_eligible": False, "full_attendance": False})
            row.update({"worked_minutes": worked, "is_15h_or_more": flag,
                        "computed_at": datetime.now(timezone.utc)})
            return "INSERT 0 1"
        assert "INSERT INTO yeoljeong_audit_logs" in sql
        self.db.audit.append(args)
        return "INSERT 0 1"

    async def fetch(self, sql, business_id, *args):
        if "FROM yeoljeong_attendance_weekly" in sql:
            week_start, *own = args
            rows = [dict(w) for w in self.db.weekly.values()
                    if w["business_id"] == business_id and w["week_start"] == week_start
                    and (not own or w["employee_email"].lower() == own[0])]
            for w in rows:
                names = [r["employee_name"] for r in self.db.rows.values()
                         if r["business_id"] == business_id and r["employee_email"] == w["employee_email"]
                         and r["deleted_at"] is None]
                w["employee_name"] = names[-1] if names else None
            return rows
        assert "FROM yeoljeong_attendance_records" in sql and "deleted_at IS NULL" in sql
        rows = [row for row in self.db.rows.values()
                if row["business_id"] == business_id and row["deleted_at"] is None]
        if "ORDER BY work_date DESC, start_at DESC" in sql:
            date_from, date_to, email, limit = args
            self.db.list_args.append(args)
            rows = [r for r in rows
                    if (date_from is None or r["work_date"] >= date_from)
                    and (date_to is None or r["work_date"] <= date_to)
                    and (email is None or r["employee_email"].lower() == email)]
            rows.sort(key=lambda r: (r["work_date"], r["start_at"]), reverse=True)
            return [self.db._project(row) for row in rows[:limit]]
        return [self.db._project(row) for row in sorted(rows, key=lambda r: r["work_date"], reverse=True)]

    async def fetchrow(self, sql, *args):
        db = self.db
        now = datetime.now(timezone.utc)
        if sql.lstrip().startswith("INSERT INTO yeoljeong_attendance_records"):
            (business_id, email, masked, name, branch, work_date, start_at, end_at,
             break_minutes, worked, wage, status, memo, actor, night) = args
            values = {"business_id": business_id, "employee_email": email,
                      "employee_email_masked": masked, "employee_name": name, "branch": branch,
                      "work_date": work_date, "start_at": start_at, "end_at": end_at,
                      "break_minutes": break_minutes, "worked_minutes": worked,
                      "night_minutes": night, "hourly_wage": wage, "status": status, "memo": memo, "created_by": actor,
                      "created_at": now, "updated_at": now, "deleted_at": None}
            existing = db._conflict(email, work_date, start_at)
            if existing:
                if existing["deleted_at"] is None or existing["business_id"] != business_id:
                    return None  # ON CONFLICT ... WHERE 불충족 → RETURNING 0행
                existing.update(values)
                return db._project(existing)
            row_id = f"att-{next(db._ids):012d}"
            db.rows[row_id] = {"id": row_id, **values}
            return db._project(db.rows[row_id])
        if sql.lstrip().startswith("SELECT"):
            row = db.rows.get(args[0])
            if row and row["business_id"] == args[1] and row["deleted_at"] is None:
                if "AND lower(employee_email)=$3" in sql and row["employee_email"].lower() != args[2]:
                    return None
                if "FOR UPDATE" in sql:
                    return {"employee_email": row["employee_email"], "work_date": row["work_date"]}
                return db._project(row)
            return None
        if "SET deleted_at=now()" in sql:
            row = db.rows.get(args[0])
            if not row or row["business_id"] != args[1] or row["deleted_at"] is not None:
                return None
            row["deleted_at"] = datetime.now(timezone.utc)
            return {"id": args[0], "employee_email": row["employee_email"], "work_date": row["work_date"]}
        if sql.lstrip().startswith("UPDATE yeoljeong_attendance_records SET"):
            (record_id, business_id, email, masked, name, branch, work_date, start_at, end_at,
             break_minutes, worked, wage, status, memo, night) = args
            row = db.rows.get(record_id)
            if not row or row["business_id"] != business_id or row["deleted_at"] is not None:
                return None
            if db._conflict(email, work_date, start_at, exclude_id=record_id):
                raise asyncpg.UniqueViolationError("duplicate key")
            row.update({"employee_email": email, "employee_email_masked": masked,
                        "employee_name": name, "branch": branch, "work_date": work_date,
                        "start_at": start_at, "end_at": end_at, "break_minutes": break_minutes,
                        "worked_minutes": worked, "hourly_wage": wage, "status": status,
                        "memo": memo, "night_minutes": night, "updated_at": now})
            return db._project(row)
        raise AssertionError(f"unexpected SQL: {sql}")

    async def fetchval(self, sql, *args):
        if "FROM obys_attendance_month_closes" in sql:
            return None
        if sql.startswith("SELECT work_date FROM yeoljeong_attendance_records"):
            row = self.db.rows.get(args[1])
            return row['work_date'] if row and row['business_id'] == args[0] and row['deleted_at'] is None else None
        business_id, email, week_start, week_end = args
        assert "SUM(worked_minutes)" in sql and "deleted_at IS NULL" in sql and "status<>'rejected'" in sql
        return sum(r["worked_minutes"] for r in self.db.rows.values()
                   if r["business_id"] == business_id and r["employee_email"] == email
                   and week_start <= r["work_date"] < week_end
                   and r["deleted_at"] is None and r["status"] != "rejected")


@pytest.fixture
def db():
    return FakeAttendanceDB()


@pytest.fixture
def client(monkeypatch, db):
    # 역할 테스트의 멤버십 변경이 다음 HTTP 테스트로 새지 않게 격리한다.
    monkeypatch.setitem(USER, "current_membership", deepcopy(USER["current_membership"]))
    async def businesses(*, user):
        assert user is USER
        return [BUSINESS]  # 현재 테넌트 소유 사업자만

    async def connect():
        return FakeConnection(db)

    monkeypatch.setattr(api.upload_svc, "list_businesses", businesses)
    monkeypatch.setattr(api.upload_svc, "_connect", connect)
    app = FastAPI()
    app.include_router(api.router, prefix="/api/v1")
    app.dependency_overrides[get_current_user] = lambda: USER
    return TestClient(app)


def _payload(**overrides):
    body = {"work_date": "2026-09-29", "employee_name": "김민수", "branch": "중화점",
            "start_at": "10:00", "end_at": "18:00", "break_minutes": 60,
            "hourly_wage": 12000, "status": "pending", "memo": "정상 근무"}
    body.update(overrides)
    return body


def _list(client):
    response = client.get(f"/api/v1/workspaces/{BUSINESS['id']}/attendance/records")
    assert response.status_code == 200
    return response.json()["records"]


def test_create_update_soft_delete_and_list_round_trip(client, db):
    created = client.post(BASE, json=_payload())
    assert created.status_code == 201, created.text
    record = created.json()["record"]
    record_id = record["id"]
    assert record["raw"]["worked_minutes"] == 420
    assert record["raw"]["employee_name"] == "김민수"
    assert record["date"] == "2026-09-29"  # 일자는 created_at 이 아니라 근무일

    listed = _list(client)
    assert [item["id"] for item in listed] == [record_id]
    assert listed[0]["raw"]["memo"] == "정상 근무"
    assert listed[0]["raw"]["hourly_wage"] == 12000

    detail = client.get(f"{BASE}/{record_id}")
    assert detail.status_code == 200
    assert detail.json()["record"]["raw"]["start_at"] == "10:00:00"

    updated = client.put(f"{BASE}/{record_id}", json=_payload(end_at="20:00", status="approved"))
    assert updated.status_code == 200, updated.text
    assert updated.json()["record"]["raw"]["worked_minutes"] == 540
    assert updated.json()["record"]["raw"]["status"] == "approved"

    deleted = client.delete(f"{BASE}/{record_id}")
    assert deleted.status_code == 200
    assert deleted.json() == {"deleted": True, "id": record_id}
    # 물리 삭제가 아니다 — 행은 남고 deleted_at 만 찍힌다.
    assert record_id in db.rows and db.rows[record_id]["deleted_at"] is not None
    assert _list(client) == []
    assert client.get(f"{BASE}/{record_id}").status_code == 404
    assert client.delete(f"{BASE}/{record_id}").status_code == 404
    assert [entry[2] for entry in db.audit] == [
        "attendance.create", "attendance.update", "attendance.delete",
    ]
    assert all(entry[1] == "owner@example.com" for entry in db.audit)


def test_soft_deleted_row_is_hidden_and_same_shift_can_be_recreated(client, db):
    first = client.post(BASE, json=_payload()).json()["record"]["id"]
    # 살아 있는 같은 키는 중복으로 거절한다.
    assert client.post(BASE, json=_payload()).status_code == 409
    assert client.delete(f"{BASE}/{first}").status_code == 200
    again = client.post(BASE, json=_payload(end_at="19:00"))
    assert again.status_code == 201
    listed = _list(client)
    assert len(listed) == 1 and listed[0]["raw"]["worked_minutes"] == 480


@pytest.mark.parametrize(
    ("start_at", "end_at", "break_minutes", "expected"),
    [
        ("10:00", "18:00", 60, 420),   # 일반 근무
        ("22:00", "06:00", 30, 450),   # 자정 넘김 + 휴게 차감
        ("18:00", "23:30", 0, 330),
        ("00:01", "00:00", 0, 1439),   # HH:MM 로 표현 가능한 최장 근무
    ],
)
def test_worked_minutes_is_computed_on_server(client, start_at, end_at, break_minutes, expected):
    response = client.post(BASE, json=_payload(start_at=start_at, end_at=end_at,
                                               break_minutes=break_minutes))
    assert response.status_code == 201, response.text
    assert response.json()["record"]["raw"]["worked_minutes"] == expected


def test_client_supplied_worked_minutes_is_ignored(client, db):
    response = client.post(BASE, json=_payload(worked_minutes=9999))
    assert response.status_code == 201
    record_id = response.json()["record"]["id"]
    assert db.rows[record_id]["worked_minutes"] == 420
    updated = client.put(f"{BASE}/{record_id}", json=_payload(worked_minutes=1))
    assert db.rows[record_id]["worked_minutes"] == 420
    assert updated.json()["record"]["raw"]["worked_minutes"] == 420


@pytest.mark.parametrize(
    "overrides",
    [
        {"start_at": "10:00", "end_at": "11:00", "break_minutes": 90},  # 음수 근무
        {"start_at": "10:00", "end_at": "10:00"},                        # 0분
        {"break_minutes": -10},
        {"work_date": "2026-9-29"},
        {"work_date": "2026-02-30"},
        {"work_date": "29/09/2026"},
        {"start_at": "9:00"},
        {"end_at": "24:00"},
        {"start_at": "10:00:00"},
        {"status": "confirmed"},
        {"hourly_wage": -1},
        {"employee_name": "   "},
        {"employee_email": "not-an-email"},
    ],
)
def test_invalid_input_is_rejected_with_400(client, db, overrides):
    response = client.post(BASE, json=_payload(**overrides))
    assert response.status_code == 400, response.text
    assert db.rows == {} and db.audit == []


def test_invalid_update_is_rejected_with_400_and_row_unchanged(client, db):
    record_id = client.post(BASE, json=_payload()).json()["record"]["id"]
    response = client.put(f"{BASE}/{record_id}", json=_payload(break_minutes=600))
    assert response.status_code == 400
    assert db.rows[record_id]["worked_minutes"] == 420


def test_more_than_24_hours_is_rejected():
    with pytest.raises(HTTPException) as err:
        api.attendance_worked_minutes(time(0, 1), time(0, 0), -120)
    assert err.value.status_code == 400


def test_other_tenant_business_cannot_read_or_write(client, db):
    foreign = f"/api/v1/workspaces/{OTHER_BUSINESS_ID}/attendance/records"
    assert client.post(foreign, json=_payload()).status_code == 404
    assert db.rows == {}

    # 다른 사업자의 행을 내 사업자 경로로 건드려도 보이지 않는다.
    foreign_row = db.seed(business_id=OTHER_BUSINESS_ID, employee_email="x@example.com",
                          employee_email_masked="", employee_name="남의 직원", branch="",
                          work_date=date(2026, 9, 29), start_at=time(9), end_at=time(18),
                          break_minutes=0, worked_minutes=540, status="pending", created_by="")
    assert client.get(f"{BASE}/{foreign_row}").status_code == 404
    assert client.put(f"{BASE}/{foreign_row}", json=_payload()).status_code == 404
    assert client.delete(f"{BASE}/{foreign_row}").status_code == 404
    assert db.rows[foreign_row]["deleted_at"] is None
    assert db.rows[foreign_row]["employee_name"] == "남의 직원"
    assert client.get(f"{foreign}/{foreign_row}").status_code == 404
    assert client.delete(f"{foreign}/{foreign_row}").status_code == 404
    assert _list(client) == []


def test_email_less_staff_are_keyed_per_business():
    values = api._attendance_values(BUSINESS["id"], api.AttendanceRecordIn(**_payload()))
    assert values["employee_email"] == f"name:{BUSINESS['id']}:김민수"
    assert values["employee_email_masked"] == ""
    with_email = api._attendance_values(
        BUSINESS["id"], api.AttendanceRecordIn(**_payload(employee_email=" Kim@Example.com ")))
    assert with_email["employee_email"] == "kim@example.com"
    assert with_email["employee_email_masked"] == "k***@example.com"


def test_attendance_write_routes_are_matched_before_generic_record_routes():
    paths = [(route.path, sorted(route.methods)) for route in api.router.routes]
    specific = paths.index(("/workspaces/{business_id}/attendance/records", ["POST"]))
    generic_post = paths.index(("/workspaces/{business_id}/{route}/records", ["POST"]))
    specific_get = paths.index(("/workspaces/{business_id}/attendance/records/{record_id}", ["GET"]))
    generic_get = paths.index(("/workspaces/{business_id}/{route}/records/{record_id}", ["GET"]))
    assert specific < generic_post and specific_get < generic_get


# ── 화면: 저장 실패를 성공처럼 보이지 않는다 ─────────────────────────────────
INDEX = Path(__file__).resolve().parents[2] / "app" / "static" / "apps" / "obys" / "index.html"


def _shift_submit_handler() -> str:
    html = INDEX.read_text(encoding="utf-8")
    start = html.index('els.shiftForm.addEventListener("submit"')
    end = html.index("els.uploadLocalShiftsBtn?.addEventListener", start)
    return html[start:end]


def test_shift_form_saves_to_server_and_reports_failure_without_clearing_form():
    handler = _shift_submit_handler()
    assert "async event" in handler
    assert "state.shifts.push" not in handler  # localStorage 가 정본이 아니다
    save = handler.index("await saveShiftToServer(shift)")
    catch = handler.index("catch (error)", save)
    failure_toast = handler.index("근태 저장 실패", catch)
    bail_out = handler.index("return;", failure_toast)
    reset = handler.index("els.shiftForm.reset()")
    success_toast = handler.index('showToast("근태를 서버에 저장했습니다.")')
    # 실패 → 실패 문구 → 폼을 비우기 전에 반환. 성공 문구는 서버 저장·재조회 뒤에만.
    assert save < catch < failure_toast < bail_out < reset < success_toast
    assert handler.index("await loadAttendanceRecords()") < success_toast
    assert '"근태를 저장했습니다."' not in handler
    # 로그인 없으면 저장하지 않고 실패로 표시한다.
    assert handler.index("if (!hasServerAuth())") < save


def test_shift_screen_posts_to_attendance_api_and_marks_local_only_rows():
    html = INDEX.read_text(encoding="utf-8")
    # workspaceApi 는 사람 화면 중복 클릭 방지(peopleFetch)를 거쳐 같은 주소로 보낸다.
    assert "peopleFetch(`/api/v1/workspaces${path}`" in html
    assert re.search(r"workspaceApi\(`/\$\{encodeURIComponent\(businessId\)\}/attendance/records`, \{\s*method: \"POST\"", html)
    assert 'method: "DELETE"' in html and "/attendance/records/${encodeURIComponent(serverShiftId)}" in html
    # 기존 로컬 근태는 버리지 않고 미저장으로 표시하고 서버로 올릴 수 있다.
    assert "미저장(로컬 전용)" in html
    assert 'id="uploadLocalShiftsBtn"' in html and "data-upload-shift=" in html
    # 서버 저장이 성공한 로컬 근태만 로컬에서 지운다.
    upload = html[html.index("async function pushLocalShifts"):]
    upload = upload[:upload.index("\n    }\n")]
    assert upload.index("await saveShiftToServer(shift)") < upload.index("state.shifts = state.shifts.filter")
    # 화면 표시 상태는 서버 허용값으로 바꿔 보낸다.
    assert 'confirmed: "approved"' in html


@pytest.mark.parametrize("role", ["member", "viewer", "owner", "admin"])
@pytest.mark.parametrize("status", ["active", "inactive"])
def test_manual_writes_require_active_admin(client, db, monkeypatch, role, status):
    created = client.post(BASE, json=_payload())
    assert created.status_code == 201, created.text
    record_id = created.json()["record"]["id"]
    before = dict(db.rows[record_id])
    audit_before = list(db.audit)
    monkeypatch.setitem(USER, "current_membership", {
        **USER["current_membership"], "role": role, "status": status,
    })
    allowed = status == "active" and role in {"owner", "admin"}
    update = client.put(f"{BASE}/{record_id}", json=_payload(hourly_wage=99999))
    create = client.post(BASE, json=_payload(start_at="09:00", hourly_wage=99999))
    delete = client.delete(f"{BASE}/{record_id}")
    expected = [200, 201, 200] if allowed else [403, 403, 403]
    assert [update.status_code, create.status_code, delete.status_code] == expected
    if not allowed:
        assert db.rows == {record_id: before}
        assert db.audit == audit_before


@pytest.mark.parametrize("mutation", ["missing", "mismatch"])
def test_manual_writes_reject_invalid_membership_before_db(client, db, monkeypatch, mutation):
    if mutation == "missing":
        monkeypatch.delitem(USER, "current_membership")
    else:
        monkeypatch.setitem(USER, "current_membership", {
            **USER["current_membership"], "tenant_id": "other-tenant",
        })

    async def connect():
        raise AssertionError("unauthorized writes must not connect")

    monkeypatch.setattr(api.upload_svc, "_connect", connect)
    assert client.post(BASE, json=_payload()).status_code == 403
    assert client.put(f"{BASE}/any", json=_payload()).status_code == 403
    assert client.delete(f"{BASE}/any").status_code == 403
    assert db.rows == {} and db.audit == []


# ── 야간시간(22:00~06:00) 산출 ────────────────────────────────────────────────
@pytest.mark.parametrize(
    ("start_at", "end_at", "break_minutes", "expected"),
    [
        ("10:00", "18:00", 60, 0),     # 야간 없음
        ("06:00", "22:00", 0, 0),      # 경계: 06:00 에 끝나는 야간·22:00 에 시작하는 야간 사이
        ("22:00", "06:00", 0, 480),    # 야간 전부, 자정 넘김
        ("22:00", "06:00", 30, 450),   # 야간 전부 + 휴게는 주간이 없으므로 야간에서 차감
        ("18:00", "02:00", 60, 240),   # 22~02 야간 240분, 휴게 60분은 주간(18~22)에서 먼저 차감
        ("20:00", "23:00", 0, 60),     # 자정 전 종료
        ("00:00", "08:00", 0, 360),    # 자정 시작, 06시까지만 야간
        ("04:00", "23:00", 0, 180),    # 새벽 2시간 + 22~23 1시간
        ("23:00", "23:30", 60, 0),     # 휴게가 근무보다 길면 0 으로 내려간다
    ],
)
def test_night_minutes(start_at, end_at, break_minutes, expected):
    assert api.attendance_night_minutes(
        time.fromisoformat(start_at), time.fromisoformat(end_at), break_minutes) == expected


def test_night_minutes_never_exceeds_worked_minutes():
    for start in range(0, 24 * 60, 37):
        for span in (1, 59, 241, 600, 1439):
            end = (start + span) % (24 * 60)
            s, e = time(start // 60, start % 60), time(end // 60, end % 60)
            for brk in (0, 30, 90):
                if span - brk < 0:
                    continue
                assert 0 <= api.attendance_night_minutes(s, e, brk) <= api.attendance_worked_minutes(s, e, brk)


def test_night_minutes_is_stored_on_create_update_and_resurrect(client, db):
    created = client.post(BASE, json=_payload(start_at="22:00", end_at="06:00", break_minutes=30))
    record_id = created.json()["record"]["id"]
    assert db.rows[record_id]["night_minutes"] == 450
    client.put(f"{BASE}/{record_id}", json=_payload(start_at="22:00", end_at="03:00", break_minutes=0))
    assert db.rows[record_id]["night_minutes"] == 300
    client.put(f"{BASE}/{record_id}", json=_payload(start_at="10:00", end_at="18:00"))
    assert db.rows[record_id]["night_minutes"] == 0
    client.delete(f"{BASE}/{record_id}")
    client.post(BASE, json=_payload(start_at="10:00", end_at="23:00", break_minutes=0))
    assert db.rows[record_id]["night_minutes"] == 60  # 되살린 행도 새 값으로


# ── 주간 집계 ────────────────────────────────────────────────────────────────
WEEKLY = f"/api/v1/workspaces/{BUSINESS['id']}/hr/attendance/weekly"
MON = date(2026, 9, 28)
EMAIL = "kim@example.com"


def _shift(client, day: str, hours: int, **extra):
    end = f"{8 + hours:02d}:00"
    response = client.post(BASE, json=_payload(
        work_date=day, start_at="08:00", end_at=end, break_minutes=0, employee_email=EMAIL, **extra))
    assert response.status_code == 201, response.text
    return response.json()["record"]["id"]


def _weekly_row(db, week=MON, business_id=BUSINESS["id"], email=EMAIL):
    return db.weekly.get((email, business_id, week))


def test_week_start_is_monday():
    assert api.attendance_week_start(date(2026, 9, 28)) == date(2026, 9, 28)   # 월
    assert api.attendance_week_start(date(2026, 10, 4)) == date(2026, 9, 28)   # 일
    assert api.attendance_week_start(date(2026, 10, 5)) == date(2026, 10, 5)   # 다음 월


def test_weekly_flag_flips_at_900_minutes_and_recomputes_on_every_write(client, db):
    first = _shift(client, "2026-09-28", 8)
    assert _weekly_row(db)["worked_minutes"] == 480
    assert _weekly_row(db)["is_15h_or_more"] is False
    second = _shift(client, "2026-10-04", 7)  # 일요일도 같은 주
    row = _weekly_row(db)
    assert row["worked_minutes"] == 900 and row["is_15h_or_more"] is True  # 정확히 15시간
    assert row["weekly_holiday_eligible"] is False and row["full_attendance"] is False
    assert row["computed_at"] is not None
    # 다음 주 첫날은 다른 주로 집계된다.
    _shift(client, "2026-10-05", 8)
    assert _weekly_row(db)["worked_minutes"] == 900
    assert _weekly_row(db, date(2026, 10, 5))["worked_minutes"] == 480

    client.put(f"{BASE}/{second}", json=_payload(
        work_date="2026-10-04", start_at="08:00", end_at="14:59", break_minutes=0, employee_email=EMAIL))
    assert _weekly_row(db)["worked_minutes"] == 480 + 419
    assert _weekly_row(db)["is_15h_or_more"] is False

    client.delete(f"{BASE}/{first}")
    assert _weekly_row(db)["worked_minutes"] == 419


def test_weekly_excludes_rejected_and_soft_deleted_rows(client, db):
    _shift(client, "2026-09-28", 8)
    rejected = _shift(client, "2026-09-29", 8, status="rejected")
    pending = _shift(client, "2026-09-30", 8, status="pending")
    assert _weekly_row(db)["worked_minutes"] == 960  # rejected 제외, pending 포함
    assert _weekly_row(db)["is_15h_or_more"] is True
    client.delete(f"{BASE}/{pending}")
    assert _weekly_row(db)["worked_minutes"] == 480
    client.put(f"{BASE}/{rejected}", json=_payload(
        work_date="2026-09-29", start_at="08:00", end_at="16:00", break_minutes=0,
        employee_email=EMAIL, status="approved"))
    assert _weekly_row(db)["worked_minutes"] == 960


def test_moving_a_record_to_another_week_recomputes_both_weeks(client, db):
    record_id = _shift(client, "2026-09-29", 8)
    client.put(f"{BASE}/{record_id}", json=_payload(
        work_date="2026-10-06", start_at="08:00", end_at="16:00", break_minutes=0, employee_email=EMAIL))
    assert _weekly_row(db)["worked_minutes"] == 0
    assert _weekly_row(db, date(2026, 10, 5))["worked_minutes"] == 480


def test_moving_a_record_to_another_employee_recomputes_both(client, db):
    record_id = _shift(client, "2026-09-29", 8)
    client.put(f"{BASE}/{record_id}", json=_payload(
        work_date="2026-09-29", start_at="08:00", end_at="16:00", break_minutes=0,
        employee_email="lee@example.com"))
    assert _weekly_row(db)["worked_minutes"] == 0
    assert _weekly_row(db, email="lee@example.com")["worked_minutes"] == 480


def test_weekly_is_keyed_per_business_and_employee(client, db):
    _shift(client, "2026-09-28", 8)
    client.post(BASE, json=_payload(work_date="2026-09-28", start_at="08:00", end_at="12:00",
                                    break_minutes=0, employee_email="lee@example.com"))
    assert _weekly_row(db)["worked_minutes"] == 480
    assert _weekly_row(db, email="lee@example.com")["worked_minutes"] == 240
    assert _weekly_row(db, business_id="biz-other-tenant") is None


def test_weekly_get_returns_flag_and_masks_email(client, db):
    _shift(client, "2026-09-28", 8)
    _shift(client, "2026-09-29", 8)
    # 주중 아무 날짜를 넘겨도 그 주의 월요일로 정규화한다.
    response = client.get(WEEKLY, params={"week_start": "2026-09-30"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["week_start"] == "2026-09-28" and body["week_end"] == "2026-10-04"
    assert body["threshold_minutes"] == 900 and body["business"]["id"] == BUSINESS["id"]
    [employee] = body["employees"]
    assert employee["worked_minutes"] == 960 and employee["is_15h_or_more"] is True
    assert employee["employee_name"] == "김민수" and employee["employee_email_masked"] == "k***@example.com"
    assert EMAIL not in response.text
    assert client.get(WEEKLY, params={"week_start": "2026-10-05"}).json()["employees"] == []


@pytest.mark.parametrize("bad", ["2026-9-28", "2026-02-30", "garbage", "28/09/2026"])
def test_weekly_get_rejects_bad_week_start(client, bad):
    assert client.get(WEEKLY, params={"week_start": bad}).status_code == 400


def test_weekly_get_scopes_by_role_and_business(client, db, monkeypatch):
    _shift(client, "2026-09-28", 8)
    client.post(BASE, json=_payload(work_date="2026-09-28", start_at="08:00", end_at="20:00",
                                    break_minutes=0, employee_email="lee@example.com"))
    params = {"week_start": "2026-09-28"}
    assert len(client.get(WEEKLY, params=params).json()["employees"]) == 2  # 관리자는 전체

    def as_role(role, email):
        monkeypatch.setitem(USER, "email", email)
        monkeypatch.setitem(USER, "current_membership", {**USER["current_membership"], "role": role})

    as_role("member", EMAIL)
    rows = client.get(WEEKLY, params=params).json()["employees"]
    assert [item["worked_minutes"] for item in rows] == [480]  # 본인 행만
    as_role("member", "")
    assert client.get(WEEKLY, params=params).json()["employees"] == []
    as_role("viewer", EMAIL)
    assert client.get(WEEKLY, params=params).status_code == 403
    as_role("owner", "owner@example.com")
    foreign = f"/api/v1/workspaces/{OTHER_BUSINESS_ID}/hr/attendance/weekly"
    assert client.get(foreign, params=params).status_code == 404


def test_weekly_route_is_registered_before_generic_routes():
    paths = [route.path for route in api.router.routes]
    weekly = paths.index("/workspaces/{business_id}/hr/attendance/weekly")
    assert weekly < paths.index("/workspaces/{business_id}/{route}/records")


# ── 목록 조회 GET /attendance/records ─────────────────────────────────────────
LIST_URL = BASE


def _seed_list(db):
    for day, start, email, name in (
        ("2026-09-28", time(9, 0), EMAIL, "김민수"),
        ("2026-09-29", time(9, 0), EMAIL, "김민수"),
        ("2026-09-29", time(14, 0), EMAIL, "김민수"),
        ("2026-09-30", time(9, 0), "lee@example.com", "이영희"),
    ):
        db.seed(business_id=BUSINESS["id"], employee_email=email, employee_name=name, branch="중화점",
                work_date=date.fromisoformat(day), start_at=start, end_at=time(18, 0),
                break_minutes=0, worked_minutes=480, status="pending")


def _as_role(monkeypatch, role, email):
    monkeypatch.setitem(USER, "email", email)
    monkeypatch.setitem(USER, "current_membership", {**USER["current_membership"], "role": role})


def test_attendance_list_route_is_registered_before_generic_routes():
    paths = [(route.path, sorted(route.methods)) for route in api.router.routes]
    specific = paths.index(("/workspaces/{business_id}/attendance/records", ["GET"]))
    assert specific < paths.index(("/workspaces/{business_id}/{route}/records", ["GET"]))
    assert specific < paths.index(("/workspaces/{business_id}/{route}/records/{record_id}", ["GET"]))


def test_attendance_list_orders_by_work_date_then_start_desc_and_keeps_front_fields(client, db):
    _seed_list(db)
    body = client.get(LIST_URL, params={"limit": 500}).json()
    raws = [(r["raw"]["work_date"], r["raw"]["start_at"]) for r in body["records"]]
    assert raws == [("2026-09-30", "09:00:00"), ("2026-09-29", "14:00:00"),
                    ("2026-09-29", "09:00:00"), ("2026-09-28", "09:00:00")]
    raw = body["records"][0]["raw"]
    for key in ("employee_name", "branch", "end_at", "break_minutes", "worked_minutes",
                "hourly_wage", "status", "memo"):
        assert key in raw
    assert body["count"] == 4 and body["route"] == "attendance"
    assert "night_minutes" not in raw and "employee_email" not in raw


def test_attendance_list_excludes_soft_deleted(client, db):
    _seed_list(db)
    next(iter(db.rows.values()))["deleted_at"] = datetime.now(timezone.utc)
    assert len(client.get(LIST_URL).json()["records"]) == 3


def test_attendance_list_limit_bounds(client, db):
    _seed_list(db)
    assert client.get(LIST_URL, params={"limit": 501}).status_code == 422
    assert client.get(LIST_URL, params={"limit": 0}).status_code == 422
    assert client.get(LIST_URL).status_code == 200
    assert db.list_args[-1][3] == 200  # 기본값
    assert client.get(LIST_URL, params={"limit": 500}).status_code == 200
    assert db.list_args[-1][3] == 500
    assert len(client.get(LIST_URL, params={"limit": 2}).json()["records"]) == 2


def test_attendance_list_from_to_filter(client, db):
    _seed_list(db)

    def days(**params):
        response = client.get(LIST_URL, params=params)
        assert response.status_code == 200, response.text
        return {r["raw"]["work_date"] for r in response.json()["records"]}

    assert days(**{"from": "2026-09-29"}) == {"2026-09-29", "2026-09-30"}
    assert days(to="2026-09-29") == {"2026-09-28", "2026-09-29"}
    assert days(**{"from": "2026-09-29", "to": "2026-09-29"}) == {"2026-09-29"}
    assert days(employee_email="LEE@example.com") == {"2026-09-30"}  # 관리자 이메일 필터(대소문자 무시)
    for bad in ({"from": "2026/09/29"}, {"to": "2026-13-40"}, {"from": "2026-10-01", "to": "2026-09-01"}):
        assert client.get(LIST_URL, params=bad).status_code == 400


def test_attendance_list_scopes_by_role_and_business(client, db, monkeypatch):
    _seed_list(db)
    assert len(client.get(LIST_URL).json()["records"]) == 4  # 관리자 전체

    _as_role(monkeypatch, "member", EMAIL)
    assert len(client.get(LIST_URL).json()["records"]) == 3  # 본인만
    # member 가 남의 이메일을 넘겨도 본인 행만 본다
    mine = client.get(LIST_URL, params={"employee_email": "lee@example.com"}).json()["records"]
    assert len(mine) == 3 and {r["raw"]["employee_name"] for r in mine} == {"김민수"}

    calls = len(db.list_args)
    _as_role(monkeypatch, "member", "")
    assert client.get(LIST_URL).json()["records"] == []
    assert len(db.list_args) == calls  # 이메일 없는 member 는 DB 조회 없이 빈 목록

    _as_role(monkeypatch, "viewer", EMAIL)
    assert client.get(LIST_URL).status_code == 403

    _as_role(monkeypatch, "owner", "owner@example.com")
    assert client.get(f"/api/v1/workspaces/{OTHER_BUSINESS_ID}/attendance/records").status_code == 404


@pytest.mark.asyncio
async def test_member_own_attendance_get_remains_allowed_and_other_detail_is_hidden(client, db, monkeypatch):
    _seed_list(db)
    _as_role(monkeypatch, "member", EMAIL)
    result = await api.list_attendance_records(
        BUSINESS["id"], limit=500, date_from="2026-09-01", date_to="2026-09-30",
        employee_email="lee@example.com", current_user=USER,
    )
    assert len(result["records"]) == 3
    assert db.list_args[-1][2] == EMAIL
    assert all(db.rows[r["id"]]["employee_email"] == EMAIL for r in result["records"])
    own = result["records"][0]["id"]
    other = next(key for key, row in db.rows.items() if row["employee_email"] != EMAIL)
    assert (await api.get_attendance_record(BUSINESS["id"], own, USER))["record"]["id"] == own
    with pytest.raises(HTTPException) as exc:
        await api.get_attendance_record(BUSINESS["id"], other, USER)
    assert exc.value.status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize('original_start,original_end,start,end,brk,day,worked', [
    ('2026-10-29T21:00:30+09:00', '2026-10-30T09:00:30+09:00', '09:00', '18:00', 60, '2026-10-29', 480),
    ('2026-10-29T09:00:30+09:00', '2026-10-29T18:00:30+09:00', '21:00', '09:00', 90, '2026-10-29', 630),
    ('2026-10-29T09:00:30+09:00', '2026-10-29T18:00:30+09:00', '09:00', '18:00', 60, '2026-10-31', 480),
])
async def test_corrected_calendar_api_roundtrip(monkeypatch, db, original_start, original_end,
                                         start, end, brk, day, worked):
    """Real HTTP update/read paths against the persisted DB fixture, then calendar helper."""
    import httpx
    async def businesses(*, user):
        return [BUSINESS]
    async def connect():
        return FakeConnection(db)
    monkeypatch.setattr(api.upload_svc, 'list_businesses', businesses)
    monkeypatch.setattr(api.upload_svc, '_connect', connect)
    app = FastAPI()
    app.include_router(api.router, prefix='/api/v1')
    async def current_user():
        return USER
    app.dependency_overrides[get_current_user] = current_user
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        created = await client.post(BASE, json=_payload(work_date='2026-10-29'))
        assert created.status_code == 201, created.text
        record_id = created.json()['record']['id']
        stored = db.rows[record_id]
        stored.update(check_in_at=original_start, check_out_at=original_end)
        evidence = (stored['check_in_at'], stored['check_out_at'])
        response = await client.put(f'{BASE}/{record_id}', json=_payload(
            work_date=day, start_at=start, end_at=end, break_minutes=brk))
        assert response.status_code == 200, response.text
        reread = await client.get(f'{BASE}/{record_id}')
        assert reread.status_code == 200
        raw = reread.json()['record']['raw']
        assert raw['work_date'] == day and raw['worked_minutes'] == worked
        # Calendar fetches full attendance rows (including immutable clock evidence).
        persisted = dict(db.rows[record_id])
        reduced = api._schedule_day_record([persisted])
        assert (reduced['check_in_at'], reduced['check_out_at']) == evidence
        schedule = dict(work_date=day, start_time=start, end_time=end,
                        break_minutes=brk, kind='work')
        judgment = api.attendance_schedule_judgment(schedule, [persisted])
        assert judgment['basis']['actual_worked_minutes'] == worked
        assert judgment['labels'] == ['정상']
        assert judgment['basis']['clock_basis'] == 'corrected_wall_clock'
        assert (stored['check_in_at'], stored['check_out_at']) == evidence
