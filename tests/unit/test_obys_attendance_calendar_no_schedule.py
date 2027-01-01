"""개인 상세 출근 달력: 근무표가 없는 날도 근태 기록을 표시한다 (2026-12-04 대표 지적).

근무표가 없으면 서버 판정은 '일정없음'이다. 예전 달력은 이 판정을 기록보다 먼저 써서
승인된 11월 근태(성신·미아 등)가 전부 '일정없음'으로 보였다.
"""
import json
import pathlib
import shutil
import subprocess

import pytest

ADMIN = pathlib.Path(__file__).resolve().parents[2] / "app/static/apps/obys/admin.html"


def _calendar_code() -> str:
    html = ADMIN.read_text(encoding="utf-8")
    records = html.index("const workDayV41=")
    days = html.index("const calendarDays=Array.from(")
    return html[records:html.index("const inMonth=", records)] + html[days:html.index("body=personSelect+", days)]


def _render(record, schedule=None) -> str:
    if not shutil.which("node"):
        pytest.skip("node 없음")
    script = (
        "const esc=v=>String(v);const raw=row=>row.__live?.raw||{};"
        "const attendanceTimeV41=v=>String(v||'').slice(0,5);"
        "const month='2026-11',first=new Date(month+'-01T12:00:00Z'),count=30,selected='staff';"
        "const todayKst='2026-12-01',displayDateV41=d=>d,absenceBtnV41=()=>'';"
        f"const personalAll={json.dumps([record] if record else [])},personal=personalAll;"
        f"const schedule={json.dumps(schedule)};"
        "const scheduleRows=schedule?[{...schedule,employee_key:selected,work_date:month+'-01'}]:[];"
        + _calendar_code()
        + r'process.stdout.write(calendarDays.match(/data-day="2026-11-01"[^>]*>.*?<br>([^<]+)<\/button>/)[1]);'
    )
    return subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True, timeout=20).stdout


def _rec(status="approved", judgment="일정없음", memo=None):
    return {"__live": {"raw": {"work_date": "2026-11-01", "start_at": "10:00:00", "end_at": "22:00:00", "status": status,
                                "memo": memo, "judgment": {"status": judgment}}}}


def test_record_without_schedule_shows_record_not_no_schedule():
    assert _render(_rec()) == "기록 10:00→22:00 · 승인"


def test_pending_record_without_schedule_shows_pending():
    assert _render(_rec(status="pending")) == "기록 10:00→22:00 · 확인대기"


def test_manual_absence_without_schedule_shows_absence():
    assert _render(_rec(status="rejected", memo="결근(대표 확인)")) == "결근"


def test_schedule_judgment_still_wins():
    assert _render(_rec(judgment="정상"), {"judgment": {"status": "지각"}}) == "지각"


def test_record_judgment_used_when_matched():
    assert _render(_rec(judgment="정상")) == "정상"


def test_empty_day_shows_no_schedule():
    assert _render(None) == "일정없음"
