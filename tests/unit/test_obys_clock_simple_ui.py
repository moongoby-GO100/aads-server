"""직원 출퇴근의 시트, 근무표, 신청, 로그인 복귀를 운영 연결 없이 확인한다."""
from pathlib import Path
import shutil
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[2]
OBYS = ROOT / "app/static/apps/obys"


@pytest.mark.skipif(not shutil.which("node"), reason="Node 실행 환경 없음")
@pytest.mark.parametrize("scenario", [
    "consent", "schedule", "permission", "missed", "history", "requests", "recovery", "login", "feedback", "timezone",
])
def test_clock_simple_ui(scenario):
    result = subprocess.run(
        ["node", "tests/unit/obys_clock_simple_ui_node.cjs", scenario],
        cwd=ROOT, text=True, capture_output=True, timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "PASS"


def test_sheet_accessibility_and_disclosure():
    html = (OBYS / "clock.html").read_text()
    sheet = html.split("<dialog ", 1)[1].split("</dialog>", 1)[0]
    assert 'role="dialog" aria-modal="true" aria-labelledby="sheetTitle"' in sheet
    assert 'id="sheetClose"' in sheet and 'id="obysNotifications"' in sheet
    assert 'id="dayView"' in sheet and 'id="editRecord"' in sheet
    assert 'id="workDate" disabled' in sheet and "한 달 근태 보기" not in html
    assert 'sheet.showModal()' in html and 'sheet.addEventListener("cancel"' in html
    assert 'event.key !== "Tab"' in html and 'returnFocus?.focus()' in html
    assert "prefers-reduced-motion" in html
    details = sheet.split('id="consentDetails"', 1)[1].split("</details>", 1)[0]
    for text in ("자세히 보기", "수집 항목", "위도·경도·오차 범위", "목적", "보관 기간", "90일", "3년",
                 "거부할 수 있습니다", "확인필요", "위치 동의 철회"):
        assert text in details
    module = (OBYS / "modules/clock-records.js").read_text()
    assert "geolocation" not in module
    assert ".memo" not in html + module
    assert "watchPosition" not in html + module and "indexedDB" not in html + module
