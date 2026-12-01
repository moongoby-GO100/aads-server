"""지시서의 보존·참조·근거 문맥 경로를 쓰기 대상에서 제외하는지 검증."""
import os

os.environ.setdefault("JWT_SECRET_KEY", "unit-test-secret")
os.environ.setdefault("E2B_API_KEY", "unit-test-e2b-key")

from app.api.pipeline_runner import _extract_target_files

FIXTURE = """1. 커널 밖 분리: backend/app/services/go100/strategy/daily_wave_trend_swing.py 는 한 바이트도 바꾸지 않는다. sha256 이 daily_wave_trend_swing_shadow.py 의 ENGINE_SHA256 과 계속 같아야 한다. ENGINE_SHA256 값과 쉐도우 파일도 바꾸지 않는다.
2. as-of 규칙 — available_at 은 created_at 만 쓴다:
   - 근거: momentum/batch_job.py UPSERT(406-416행)는 재계산 때 created_at 을 원래 값으로 두고 updated_at 만 바꾼다.
"""


def _joined(instr):
    return "\n".join(sorted(_extract_target_files(instr)))


def test_fixture_nonwrite_paths_excluded():
    out = _joined(FIXTURE)
    assert "batch_job.py" not in out
    assert "daily_wave_trend_swing.py" not in out


def test_fixture_with_write_line_keeps_target():
    out = _joined(FIXTURE + "3. 수정: scripts/go100/foo.py\n")
    assert "scripts/go100/foo.py" in out
    assert "batch_job.py" not in out


def test_same_line_write_expression_wins():
    out = _joined("app/x.py 를 수정한다. 근거: app/y.py\n")
    assert "app/x.py" in out
    assert "app/y.py" in out


def test_preserve_and_read_only_excluded():
    assert "app/z.py" not in _joined("보존: app/z.py\n")
    assert "app/z.py" not in _joined("app/z.py 는 읽기만 한다\n")


def test_explicit_target_files_header_unchanged():
    out = _joined("TARGET_FILES:\n- app/a.py\n\n본문: app/a.py 는 참조용 아님\n")
    assert "app/a.py" in out


def test_conjugated_nonwrite_forms_excluded():
    assert "app/x.py" not in _joined("수정하지 않는다: app/x.py\n")
    assert "app/x.py" not in _joined("수정하지 않습니다: app/x.py\n")
    assert "app/z.py" not in _joined("읽기 전용: app/z.py\n")
    assert "app/w.py" not in _joined("app/w.py 는 건드리지 않는다\n")


def test_explicit_mode_unchanged_by_nonwrite_filter():
    from app.api.pipeline_runner import _parse_write_scope

    scope = _parse_write_scope("TARGET_FILES: app/a.py\n참조: docs/CHANGELOG.md\n")
    assert set(scope.write) == {"server:app/a.py", "server:docs/CHANGELOG.md"}  # 변경 전 구현 결과 고정
    assert set(scope.undeclared) == set()


def test_multiline_list_item_context():
    out = _joined("- 보존 대상:\n  app/z.py\n- 수정: app/y.py\n")
    assert "app/z.py" not in out
    assert "app/y.py" in out


def test_continuation_line_with_write_expression_stays_write():
    out = _joined("- 보존 대상:\n  수정: app/y.py\n")
    assert "app/y.py" in out


def test_continuation_mixed_excludes_plain_keeps_write():
    out = _joined("- 보존 대상:\n  app/z.py\n  수정: app/y.py\n")
    assert "app/z.py" not in out
    assert "app/y.py" in out
