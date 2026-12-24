"""익월 근무표의 자동 조회, 승인 범위, 재조회 및 오류 복구를 모의 API로 검증한다."""
from pathlib import Path
import shutil
import subprocess

ROOT = Path(__file__).resolve().parents[2]


def test_next_month_schedule_ui():
    assert shutil.which('node'), 'Node 실행 환경 없음 — 필수 UI 검증 불가'
    result = subprocess.run(
        ['node', 'tests/unit/obys_attendance_next_month.cjs'],
        cwd=ROOT, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert '# fail 0' in result.stdout and any(line.startswith('ok ') for line in result.stdout.splitlines())
