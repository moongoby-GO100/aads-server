"""code_review_result_evidence 마이그레이션의 롤백 경계(소유 표식·적용 기록) 정적 검사."""
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
FORWARD = ROOT / "migrations" / "20261130_code_review_result_evidence.sql"
ROLLBACK = ROOT / "migrations" / "rollback" / "20261130_code_review_result_evidence.down.sql"

MARKER = "aads-migration:20261130_code_review_result_evidence"
RECORD = "migrations/20261130_code_review_result_evidence.sql"


def strip_comments(text: str) -> str:
    return "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("--"))


def _pos(pattern: str, body: str, start: int = 0, flags: int = re.I):
    m = re.compile(pattern, flags).search(body, start)
    return m.start() if m else -1


def check_forward(text: str) -> list[str]:
    body = strip_comments(text)
    problems: list[str] = []
    add = _pos(r"ADD\s+COLUMN\b", body)
    if add < 0:
        return ["ADD COLUMN 없음"]
    if re.search(r"ADD\s+COLUMN\s+IF\s+NOT\s+EXISTS", body, re.I):
        problems.append("ADD COLUMN 에 IF NOT EXISTS 가 있다")
    pre = _pos(r"RAISE\s+EXCEPTION", body)
    if pre < 0 or pre > add or _pos(r"information_schema\.columns", body) > add:
        problems.append("사전 존재 RAISE 가 ADD COLUMN 보다 앞에 없다")
    cm = _pos(r"COMMENT\s+ON\s+COLUMN\s+public\.code_review_requests\.result_evidence\s+IS\s+'"
              + re.escape(MARKER) + "'", body)
    if cm < add:
        problems.append("COMMENT 표식이 ADD COLUMN 뒤에 없다")
    cd = _pos(r"col_description", body, cm if cm >= 0 else 0)
    if cd < 0 or not re.search(r"IS\s+DISTINCT\s+FROM\s+'" + re.escape(MARKER) + "'", body[cd:], re.I):
        problems.append("사후 검증에 col_description 표식 비교가 없다")
    if not re.search(r"SET\s+LOCAL\s+lock_timeout", body, re.I) or not re.search(
            r"SET\s+LOCAL\s+statement_timeout", body, re.I):
        problems.append("SET LOCAL 두 줄 없음")
    if MARKER not in text:
        problems.append("표식 상수 불일치")
    return problems


def check_rollback(text: str) -> list[str]:
    body = strip_comments(text)
    problems: list[str] = []
    drops = list(re.finditer(r"DROP\s+COLUMN\b", body, re.I))
    if len(drops) != 1:
        problems.append(f"DROP COLUMN 이 {len(drops)}회")
        if not drops:
            return problems
    drop = drops[0].start()
    if re.search(r"CASCADE", body, re.I):
        problems.append("CASCADE 사용")
    cmp_ = _pos(r"IS\s+DISTINCT\s+FROM\s+'" + re.escape(MARKER) + "'", body)
    if cmp_ < 0 or cmp_ > drop:
        problems.append("표식 비교가 DROP 보다 앞에 없다")
    else:
        m = re.compile(r"IF\b.*?END\s+IF;", re.I | re.S).search(body, cmp_ - 60)
        blk = body[cmp_:m.end()] if m and m.end() > cmp_ else ""
        if not re.search(r"RAISE\s+EXCEPTION", blk, re.I) or re.search(r"\bRETURN\b|RAISE\s+NOTICE", blk, re.I):
            problems.append("불일치 분기가 RAISE EXCEPTION 으로 끝나지 않는다")
    commit = _pos(r"\bCOMMIT\s*;", body)
    if _pos(r"\bBEGIN\s*;", body) < 0 or commit < 0:
        problems.append("BEGIN/COMMIT 없음")
    where = r"DELETE\s+FROM\s+schema_migrations\s+WHERE\s+filename\s*=\s*'" + re.escape(RECORD) + "'"
    after = [m for m in re.finditer(where, body, re.I) if m.start() > drop and (commit < 0 or m.start() < commit)]
    if not after:
        problems.append("DROP 뒤·COMMIT 앞의 한정된 DELETE 가 없다")
    for m in re.finditer(r"DELETE\s+FROM\s+schema_migrations\b(?!\s+WHERE\s+filename\s*=\s*'"
                         + re.escape(RECORD) + "')", body, re.I):
        problems.append("WHERE 로 한정되지 않은 DELETE")
        break
    if not re.search(r"SET\s+LOCAL\s+lock_timeout", body, re.I):
        problems.append("SET LOCAL 없음")
    if MARKER not in text:
        problems.append("표식 상수 불일치")
    return problems


def test_original_files_pass():
    assert check_forward(FORWARD.read_text()) == []
    assert check_rollback(ROLLBACK.read_text()) == []


def test_marker_same_in_both_sql_and_test():
    assert MARKER in FORWARD.read_text()
    assert MARKER in ROLLBACK.read_text()
    assert MARKER.endswith(FORWARD.stem)


def _sub(text: str, old: str, new: str) -> str:
    assert old in text, old
    return text.replace(old, new, 1)


_MISMATCH_RAISE = "RAISE EXCEPTION 'result_evidence ownership marker mismatch (comment=%); refusing to drop', v_comment;"
_DELETE = "    DELETE FROM schema_migrations WHERE filename = '" + RECORD + "';\nEND;"

ROLLBACK_MUTANTS = {
    "mismatch_raise_to_return": lambda t: _sub(t, _MISMATCH_RAISE, "RETURN;"),
    "drop_cascade": lambda t: _sub(t, "DROP COLUMN result_evidence;", "DROP COLUMN result_evidence CASCADE;"),
    "delete_without_where": lambda t: _sub(
        t, _DELETE, "    DELETE FROM schema_migrations;\nEND;"),
    "delete_removed": lambda t: _sub(t, _DELETE, "END;"),
    "unconditional_drop_added": lambda t: _sub(
        t, "BEGIN;\n", "BEGIN;\nALTER TABLE public.code_review_requests DROP COLUMN result_evidence;\n"),
}
FORWARD_MUTANTS = {
    "if_not_exists_added": lambda t: _sub(t, "ADD COLUMN result_evidence", "ADD COLUMN IF NOT EXISTS result_evidence"),
    "precheck_removed": lambda t: re.sub(
        r"DO \$\$\nBEGIN\n    IF EXISTS \(.*?END IF;\nEND;\n\$\$;\n", "", t, count=1, flags=re.S),
}


@pytest.mark.parametrize("name", sorted(ROLLBACK_MUTANTS))
def test_rollback_mutants_rejected(name):
    mutated = ROLLBACK_MUTANTS[name](ROLLBACK.read_text())
    assert mutated != ROLLBACK.read_text()
    assert check_rollback(mutated), name


@pytest.mark.parametrize("name", sorted(FORWARD_MUTANTS))
def test_forward_mutants_rejected(name):
    mutated = FORWARD_MUTANTS[name](FORWARD.read_text())
    assert mutated != FORWARD.read_text()
    assert check_forward(mutated), name


def test_record_name_matches_apply_script_convention():
    # apply_migration.sh 는 저장소 루트 기준 상대경로를 filename 으로 기록한다.
    assert RECORD == FORWARD.relative_to(ROOT).as_posix()
