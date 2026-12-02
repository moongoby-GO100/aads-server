"""20261201_runner_reasoning_effort 마이그레이션 정적 시험(실 PG 없음)."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
UP = (ROOT / 'migrations/20261201_runner_reasoning_effort.sql').read_text()
DOWN = (ROOT / 'migrations/rollback/20261201_runner_reasoning_effort.down.sql').read_text()
DEFERRED_PATH = ROOT / 'migrations/deferred/20261202_runner_reasoning_effort_validate.sql'
DEFERRED = DEFERRED_PATH.read_text()


def code(sql):
    return '\n'.join(l for l in sql.splitlines() if not l.lstrip().startswith('--'))


def test_up_default_literal_exact():
    assert "'''default''::character varying'" in UP
    assert "'''default'''::character varying" not in UP


def test_up_structure():
    c = code(UP)
    assert len(re.findall(r'ADD COLUMN IF NOT EXISTS', c)) == 3
    assert not re.search(r'VARCHAR DEFAULT \'default\' CHECK', c)
    assert 'NOT VALID' in c
    assert 'pg_constraint' in c and 'information_schema.table_constraints' not in c
    assert "SET LOCAL lock_timeout" in c and "SET LOCAL statement_timeout" in c
    assert 'BEGIN;' not in c and 'COMMIT;' not in c


def test_up_ownership_check_before_add_column():
    c = code(UP)
    assert c.index('RAISE EXCEPTION') < c.index('ADD COLUMN IF NOT EXISTS')
    assert c.count('aads-migration:20261201_runner_reasoning_effort') >= 4
    assert 'COMMENT ON COLUMN' in c


def test_deferred_wrapped_in_transaction():
    c = code(DEFERRED)
    assert c.index('BEGIN;') < c.index('SET LOCAL lock_timeout')
    assert "SET LOCAL lock_timeout = '5s'" in c and "SET LOCAL statement_timeout = '300s'" in c
    assert c.index('VALIDATE CONSTRAINT pipeline_jobs_reasoning_effort_source_check') < c.index('COMMIT;')
    assert c.index('SET LOCAL statement_timeout') < c.index('VALIDATE')


def test_deferred_not_auto_applied():
    # scripts/apply_release_migrations.sh 의 파일 수집은 find "$ROOT/migrations" -maxdepth 1 -name '*.sql' 이다.
    arm = (ROOT / 'scripts/apply_release_migrations.sh').read_text()
    assert "-maxdepth 1" in arm and "-name '*.sql'" in arm
    assert 'deferred' not in arm
    assert 'deferred' not in (ROOT / 'scripts/apply_migration.sh').read_text()
    # deploy.sh 는 migrations/deferred 를 적용 대상으로 넘기지 않는다(--only 목록에도 없다).
    deploy = (ROOT / 'deploy.sh').read_text()
    assert 'migrations/deferred' not in deploy
    assert DEFERRED_PATH.parent.name == 'deferred'


def test_down_sql_branches():
    c = code(DOWN)
    assert c.index('BEGIN;') < c.index('SET LOCAL') and 'COMMIT;' in c
    assert 'v_present' in c and 'RAISE EXCEPTION' in c
    assert 'IS DISTINCT FROM' in c and 'IS NOT DISTINCT FROM' in c
    assert 'schema_migrations' in c


def test_down_zero_branch_has_no_drop():
    c = code(DOWN)
    start = c.index('IF v_present = 0 THEN')
    end = c.index('ELSIF v_present < 3 THEN', start)
    assert start < end
    assert 'DROP' not in c[start:end]
    # 1~2 분기: 다음 ELSE 까지 DROP 없음, RAISE 있음
    s2 = end
    e2 = c.index('ELSE', s2 + len('ELSIF'))
    assert 'DROP' not in c[s2:e2] and 'RAISE EXCEPTION' in c[s2:e2]
    assert 'DROP' in c[e2:]
