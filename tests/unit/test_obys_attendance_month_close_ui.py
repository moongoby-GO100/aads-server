"""월 확정 달력의 실제 UI 이벤트를 Node에서 검증한다."""
from pathlib import Path
import shutil
import subprocess

ROOT = Path(__file__).resolve().parents[2]


def test_month_close_calendar_ui():
    assert shutil.which('node'), 'Node 실행 환경 없음 — 필수 UI 검증 불가'
    result = subprocess.run(['node', 'tests/unit/obys_attendance_month_close_ui.cjs'], cwd=ROOT,
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'PASS' in result.stdout
