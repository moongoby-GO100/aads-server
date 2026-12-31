"""직원 달력의 월별 조회, 날짜 시트와 신청을 실제 화면 스크립트로 검증한다."""
from pathlib import Path
import shutil
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.skipif(not shutil.which("node"), reason="Node 실행 환경 없음")
@pytest.mark.parametrize("scenario", [
    "privacy", "months", "stale", "calendarDays", "calendarRequests", "calendarLocks",
])
def test_clock_calendar(scenario):
    result = subprocess.run(
        ["node", "tests/unit/obys_clock_simple_ui_node.cjs", scenario],
        cwd=ROOT, text=True, capture_output=True, timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "PASS"
