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
START = '${esc(schedule?.judgment?.status||'
END = ':"일정없음"))}'


def _cell_expression() -> str:
    html = ADMIN.read_text(encoding="utf-8")
    calendar = html.index('class="btn calendar-day-open"')
    start = html.index(START, calendar)
    end = html.index(END, start) + len(END)
    return html[start + 2:end - 1]  # ${ ... } 안쪽


def _render(record, schedule=None) -> str:
    if not shutil.which("node"):
        pytest.skip("node 없음")
    script = (
        "const esc=v=>String(v);const raw=row=>row.__live?.raw||{};"
        "const attendanceTimeV41=v=>String(v||'').slice(0,5);"
        f"const r={json.dumps(record)};const schedule={json.dumps(schedule)};"
        f"process.stdout.write(String({_cell_expression()}));"
    )
    return subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True, timeout=20).stdout


def _rec(status="approved", judgment="일정없음", memo=None):
    return {"__live": {"raw": {"start_at": "10:00:00", "end_at": "22:00:00", "status": status,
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
