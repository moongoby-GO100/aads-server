"""release_migration_autoverify: 추가형 변경과 제약 완화를 허용하고 데이터 변경을 막는다."""
import importlib.util
from pathlib import Path
from subprocess import CompletedProcess

import pytest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("autoverify", ROOT / "scripts/release_migration_autoverify.py")
av = importlib.util.module_from_spec(spec)
spec.loader.exec_module(av)


def _classify(tmp_path, sql):
    p = tmp_path / "20990101_x.sql"
    p.write_text(sql)
    return av.classify_files([p])


@pytest.mark.parametrize("sql", [
    "CREATE TABLE IF NOT EXISTS t (id int primary key, note text DEFAULT 'a;b');",
    "ALTER TABLE milestones ADD COLUMN IF NOT EXISTS review_rejected_at timestamptz NULL;",
    "ALTER TABLE t ADD COLUMN a int, ADD COLUMN b text;",
    "CREATE INDEX IF NOT EXISTS ix ON t (a);",
    # 함수 본문의 DELETE 는 적용 시점에 실행되지 않는다.
    "CREATE OR REPLACE FUNCTION prune() RETURNS int LANGUAGE plpgsql AS $$ BEGIN DELETE FROM t WHERE a < 1; RETURN 0; END $$;",
    "DROP TRIGGER IF EXISTS trg ON t; CREATE TRIGGER trg BEFORE INSERT ON t FOR EACH ROW EXECUTE FUNCTION prune();",
    "BEGIN; COMMENT ON TABLE t IS 'x'; COMMIT;",
    "INSERT INTO t (id) VALUES (1) ON CONFLICT DO NOTHING;",
    "-- UPDATE t SET a = 1; 주석은 무시\nCREATE TABLE IF NOT EXISTS u (id int);",
])
def test_additive_sql_is_safe(tmp_path, sql):
    assert _classify(tmp_path, sql) == []


@pytest.mark.parametrize("sql,needle", [
    ("UPDATE goals SET progress = 1;", "허용 목록 밖"),
    ("DELETE FROM t WHERE id = 1;", "허용 목록 밖"),
    ("DROP TABLE t;", "허용 목록 밖"),
    ("ALTER TABLE t DROP COLUMN a;", "ALTER TABLE"),
    ("ALTER TABLE t ALTER COLUMN a TYPE bigint;", "ALTER TABLE"),
    ("ALTER TABLE t ADD COLUMN a int, DROP CONSTRAINT IF EXISTS c;", "ALTER TABLE"),
    ("DO $$ BEGIN UPDATE t SET a = 1; END $$;", "DO 블록"),
    ("INSERT INTO t (id) VALUES (1) ON CONFLICT (id) DO UPDATE SET id = 2;", "DO UPDATE"),
    ("CREATE INDEX CONCURRENTLY IF NOT EXISTS ix ON t (a);", "CONCURRENTLY"),
    ("TRUNCATE t;", "허용 목록 밖"),
])
def test_data_changing_sql_is_blocked(tmp_path, sql, needle):
    problems = _classify(tmp_path, sql)
    assert problems and needle in problems[0], problems


def test_trial_sql_wraps_in_rollback_and_drops_file_commit(tmp_path):
    p = tmp_path / "20990101_x.sql"
    p.write_text("BEGIN;\nCREATE TABLE IF NOT EXISTS t (id int);\nCOMMIT;\n")
    sql = av.trial_sql([p])
    lines = [x for x in sql.splitlines() if x.strip()]
    assert lines[0] == "BEGIN;" and lines[-1] == "ROLLBACK;"
    assert "COMMIT" not in sql
    assert "lock_timeout" in sql


def test_expected_objects_for_postcheck(tmp_path):
    p = tmp_path / "20990101_x.sql"
    p.write_text(
        "CREATE TABLE IF NOT EXISTS pipeline_job_checkpoints (id bigserial);\n"
        "ALTER TABLE milestones ADD COLUMN IF NOT EXISTS review_rejected_at timestamptz;\n"
        "CREATE OR REPLACE FUNCTION aads_prune() RETURNS int LANGUAGE sql AS $$ SELECT 1 $$;\n"
        "CREATE INDEX IF NOT EXISTS idx_pjc ON pipeline_job_checkpoints (id);\n")
    assert av.expected_objects([p]) == [
        ("table", "public", "pipeline_job_checkpoints", ""),
        ("column", "public", "milestones", "review_rejected_at"),
        ("function", "public", "aads_prune", ""),
        ("index", "public", "idx_pjc", ""),
    ]


def test_current_pending_migrations_are_additive():
    files = [ROOT / "migrations/20261104_milestone_review_rejected_at.sql",
             ROOT / "migrations/20261104_pipeline_job_checkpoints.sql"]
    files = [f for f in files if f.exists()]
    assert av.classify_files(files) == []


@pytest.mark.parametrize("action", [
    "ALTER COLUMN model SET DEFAULT NULL",
    "ALTER COLUMN model SET DEFAULT 0",
    "ALTER COLUMN model SET DEFAULT -1.25e+2",
    "ALTER COLUMN model SET DEFAULT TRUE",
    "ALTER COLUMN model SET DEFAULT FALSE",
    "ALTER COLUMN model SET DEFAULT now()",
    "ALTER COLUMN model SET DEFAULT CURRENT_TIMESTAMP",
    "ALTER COLUMN model SET DEFAULT 'x'::character varying",
    "ALTER COLUMN model SET DEFAULT 'it''s, (fine)'::text",
    "ALTER COLUMN model DROP DEFAULT",
    'ALTER COLUMN "model" DROP DEFAULT',
    "ALTER COLUMN model DROP NOT NULL",
    'ALTER COLUMN "model name" DROP NOT NULL',
    "ALTER COLUMN model SET DEFAULT NULL, ALTER COLUMN b DROP DEFAULT",
    "ADD COLUMN b text, ALTER COLUMN model SET DEFAULT NULL",
])
def test_default_only_changes_are_safe(tmp_path, action):
    assert _classify(tmp_path, f"ALTER TABLE pipeline_jobs {action};") == []


@pytest.mark.parametrize("action", [
    "ADD COLUMN x text DEFAULT $$a, ALTER COLUMN b DROP DEFAULT,$$, DROP COLUMN c",
    "ADD COLUMN x text DEFAULT $t$a, ALTER COLUMN b SET DEFAULT NULL,$t$, DROP COLUMN c",
    "ADD COLUMN x text DEFAULT 'a', ALTER COLUMN b DROP DEFAULT, DROP COLUMN c",
    "ALTER COLUMN model SET NOT NULL",
    "ALTER COLUMN model TYPE text",
    "ALTER COLUMN model SET DATA TYPE text",
    "ALTER COLUMN model DROP NOT NULL, DROP COLUMN b",
    "ALTER COLUMN model TYPE text USING model::text",
    "ALTER COLUMN model SET DEFAULT (SELECT 1)",
    "ALTER COLUMN model SET DEFAULT gen_x()",
    "ALTER COLUMN model SET DEFAULT NULL, DROP COLUMN b",
    "ALTER model SET DEFAULT NULL",
    "ALTER COLUMN model SET DEFAULT NULL::text",
    "ALTER COLUMN model SET DEFAULT 0 + 1",
    "ALTER COLUMN model SET DEFAULT CURRENT_TIMESTAMP AT TIME ZONE 'UTC'",
    "ALTER COLUMN model SET DEFAULT 'a;b'",
    "ALTER COLUMN model SET DEFAULT 'unterminated",
    "ALTER COLUMN model SET DEFAULT $$x$$",
    "ALTER COLUMN model SET DEFAULT NULL; DELETE FROM pipeline_jobs",
    "ALTER COLUMN model SET DEFAULT 'a'::text USING model",
    "ALTER COLUMN model SET DEFAULT 'a'::using",
    "ALTER COLUMN model SET DEFAULT 'a\\b'",
])
def test_unsafe_default_or_column_changes_are_blocked(tmp_path, action):
    assert _classify(tmp_path, f"ALTER TABLE pipeline_jobs {action};")


def test_model_default_null_migration_is_safe():
    assert av.classify_files([ROOT / "migrations/20261106_pipeline_jobs_model_default_null.sql"]) == []


@pytest.mark.parametrize("suffix", ["count", "time"])
def test_session_auto_approve_constraint_relaxations_are_candidates(suffix):
    path = ROOT / f"migrations/20261205_session_auto_approve_unlimited_{suffix}.sql"
    assert av.classify_files([path]) == []
    if suffix == "count":
        sql = av.trial_sql([path])
        lock = "LOCK TABLE public.session_auto_approve_policies IN ACCESS EXCLUSIVE MODE;"
        assert sql.index(lock) < sql.index("INTO STRICT max_count_check") < sql.index("DROP CONSTRAINT")
        assert sql.count("AND contype = 'c'") == 2


@pytest.mark.parametrize("sql", [
    "ALTER TABLE t DROP CONSTRAINT c, ADD CONSTRAINT c CHECK (x > 0);",
    "ALTER TABLE t DROP CONSTRAINT IF EXISTS c; ALTER TABLE T ADD CONSTRAINT c CHECK (x > 0);",
    'ALTER TABLE s."T" DROP CONSTRAINT "C"; ALTER TABLE s."T" ADD CONSTRAINT "C" CHECK (x > 0);',
    "DO $d1$ BEGIN ALTER TABLE t DROP CONSTRAINT c; ALTER TABLE t ADD CONSTRAINT c CHECK (x > 0); END $d1$;",
])
def test_same_name_check_replacement_is_a_candidate(tmp_path, sql):
    assert _classify(tmp_path, sql) == []


@pytest.mark.parametrize("sql", [
    "ALTER TABLE t DROP CONSTRAINT fk_x;",
    "ALTER TABLE t DROP CONSTRAINT c; ALTER TABLE t ADD CONSTRAINT other CHECK (x > 0);",
    "ALTER TABLE t DROP CONSTRAINT c; ALTER TABLE u ADD CONSTRAINT c CHECK (x > 0);",
    'ALTER TABLE t DROP CONSTRAINT "C"; ALTER TABLE t ADD CONSTRAINT c CHECK (x > 0);',
    "ALTER TABLE t DROP CONSTRAINT c CASCADE, ADD CONSTRAINT c CHECK (x > 0);",
    "ALTER TABLE t DROP CONSTRAINT c, DROP CONSTRAINT IF EXISTS c, ADD CONSTRAINT c CHECK (x > 0);",
    "ALTER TABLE t DROP CONSTRAINT c, ADD CONSTRAINT c UNIQUE (x);",
    "ALTER TABLE t ADD CONSTRAINT c CHECK (x > 0) NOT VALID;",
    "ALTER TABLE t DROP CONSTRAINT c, ADD CONSTRAINT c CHECK (x > 0) NOT /* comment */ VALID;",
    "ALTER TABLE t DROP CONSTRAINT c, ADD CONSTRAINT c CHECK (x > 0) NOT ENFORCED;",
    "DO $$ BEGIN ALTER TABLE t DROP CONSTRAINT c, ADD CONSTRAINT c CHECK (x > 0); DELETE FROM t; END $$;",
    "DO $d1$ BEGIN ALTER TABLE t DROP CONSTRAINT c, ADD CONSTRAINT c CHECK (x > 0); DELETE FROM t; END $d1$;",
    "DO 'BEGIN ALTER TABLE t DROP CONSTRAINT c; END';",
    "DO $$ BEGIN ALTER TABLE t DROP CONSTRAINT c; END $$;",
    "DO $$ BEGIN ALTER TABLE t DROP CONSTRAINT c, ADD CONSTRAINT c CHECK (x > 0) NOT VALID; END $$;",
    "ALTER TABLE t DROP CONSTRAINT c; SET search_path TO other; ALTER TABLE t ADD CONSTRAINT c CHECK (x > 0);",
])
def test_unpaired_or_unvalidated_check_replacement_is_blocked(tmp_path, sql):
    assert _classify(tmp_path, sql)


def test_check_replacement_cannot_pair_across_files(tmp_path):
    drop = tmp_path / "drop.sql"
    add = tmp_path / "add.sql"
    drop.write_text("ALTER TABLE t DROP CONSTRAINT c;")
    add.write_text("ALTER TABLE t ADD CONSTRAINT c CHECK (x > 0);")
    assert av.classify_files([drop, add])


@pytest.mark.parametrize("old, new", [
    ("contype = 'c'", "contype = 'f'"),
    ("ADD CONSTRAINT %1$I", "ADD CONSTRAINT %2$I"),
    ("public.session_auto_approve_policies'::regclass", "public.other_policies'::regclass"),
    ("max_count_check, used_count_check);", "max_count_check, used_count_check); DELETE FROM public.session_auto_approve_policies;"),
])
def test_dynamic_check_requires_catalog_bound_names_and_only_check_replacements(tmp_path, old, new):
    sql = (ROOT / "migrations/20261205_session_auto_approve_unlimited_count.sql").read_text()
    assert _classify(tmp_path, sql.replace(old, new, 1))


@pytest.mark.parametrize("error", [None, "CHECK replacement target is missing or not a CHECK", "check constraint violated by some row"])
def test_trial_checks_constraint_type_before_drop_and_propagates_validation_failure(tmp_path, monkeypatch, error):
    path = tmp_path / "replace.sql"
    path.write_text("ALTER TABLE public.t DROP CONSTRAINT IF EXISTS fk_x;\n"
                    "ALTER TABLE public.t ADD CONSTRAINT fk_x CHECK (x > 0);")
    assert av.classify_files([path]) == []  # The catalog determines the constraint type.

    def psql(sql):
        assert sql.startswith("BEGIN;\n") and sql.endswith("ROLLBACK;\n")
        assert sql.index("LOCK TABLE public.t IN ACCESS EXCLUSIVE MODE") < sql.index("pg_catalog.pg_constraint")
        assert sql.index("contype = 'c'") < sql.index("DROP CONSTRAINT") < sql.index("ADD CONSTRAINT")
        assert "7075626c69632e74" in sql and "666b5f78" in sql  # public.t and fk_x literals
        stderr = f"ERROR:  {error}\nCONTEXT:  SQL statement\n" if error else ""
        return CompletedProcess([], int(bool(error)), stdout="", stderr=stderr)

    monkeypatch.setattr(av, "_psql", psql)
    assert av.trial([path]) == (f"ERROR:  {error}" if error else None)


@pytest.mark.parametrize("prefix", ["E", "e"])
def test_escape_string_does_not_hide_drop_column(tmp_path, prefix):
    sql = rf"ALTER TABLE t ADD COLUMN x text DEFAULT {prefix}'\'', DROP COLUMN c, ADD COLUMN y text DEFAULT '';"
    statements = av.split_statements(sql)
    assert len(statements) == 1
    assert "DROP COLUMN C" in statements[0]["shape"]
    assert "DROP COLUMN" in _classify(tmp_path, sql)[0]


@pytest.mark.parametrize("sql", [
    "ALTER TABLE t ADD COLUMN x text DEFAULT E'unterminated",
    "INSERT INTO t (a) VALUES (e'unterminated",
    "CREATE TABLE IF NOT EXISTS t (a text DEFAULT E'unterminated",
    "INSERT INTO t VALUES (E'trailing\\",
])
def test_unterminated_escape_string_fails_closed(tmp_path, sql):
    assert "판정 불가: 미종결 이스케이프 문자열" in _classify(tmp_path, sql)[0]


@pytest.mark.parametrize("sql", [
    r"INSERT INTO t (a) VALUES (E'line1\nline2');",
    r"INSERT INTO t (a) VALUES ('a\b');",
    "ALTER TABLE t ADD COLUMN name text;",
    "CREATE TABLE IF NOT EXISTS e (id int);",
    "ALTER TABLE pipeline_jobs ALTER COLUMN model SET DEFAULT NULL;",
    r"INSERT INTO t VALUES (e'it''s; fine', E'a\\');",
    r"CREATE FUNCTION f() RETURNS text AS $tag$ SELECT E'\''; $tag$ LANGUAGE sql;",
])
def test_escape_string_safe_cases(tmp_path, sql):
    assert _classify(tmp_path, sql) == []


def test_escape_strings_preserve_text_and_statement_boundaries():
    first = r"INSERT INTO t VALUES (E'it\'s; fine', e'it''s; fine')"
    statements = av.split_statements(first + "; DELETE FROM t;")
    assert len(statements) == 2
    assert statements[0]["text"] == first
    assert statements[0]["shape"] == "INSERT INTO T VALUES ('S', 'S')"
    assert av.classify_statement(statements[1])


@pytest.mark.parametrize("identifier", ["name", "name$", "name_", "name1", "이름"])
def test_identifier_suffix_is_not_escape_prefix(identifier):
    statement = av.split_statements(f"INSERT INTO t VALUES ({identifier}E'x');")[0]
    assert f"{identifier.upper()}E'S'" in statement["shape"]


def test_pending_migrations_remain_safe_with_escape_string_scanner():
    # 승인된 회귀 대체 기준: 저장소의 대기 마이그레이션과 위 안전/위험 사례.
    files = [ROOT / "migrations/20261104_milestone_review_rejected_at.sql",
             ROOT / "migrations/20261104_pipeline_job_checkpoints.sql",
             ROOT / "migrations/20261106_pipeline_jobs_model_default_null.sql"]
    assert all(path.is_file() for path in files)
    assert av.classify_files(files) == []


def test_review_content_deterministic_checks_pass(tmp_path):
    """review_content 결과를 doc_review_rubric.run_checks 에 넣었을 때 required_sections, paths_exist 통과."""
    from app.services.doc_review_rubric import run_checks

    p = tmp_path / "20990101_sample.sql"
    p.write_text("CREATE TABLE IF NOT EXISTS sample_tbl (id serial primary key);\n")
    down = tmp_path / "rollback" / "20990101_sample.down.sql"
    down.parent.mkdir(parents=True, exist_ok=True)
    down.write_text("DROP TABLE IF EXISTS sample_tbl;\n")

    content = av.review_content([p], release_sha="abcdef123456")
    file_facts = content.split("### 실제 적용 절차")[1].split("### 2. 적용 후 검증 기준")[0]
    assert "DROP NOT NULL" not in file_facts
    assert "pg_constraint.contype='c'" not in file_facts

    empty_root = tmp_path / "empty_root"
    empty_root.mkdir()
    checks = run_checks("contract", "릴리스 마이그레이션 자동 검증 교차 검토", content, "contract", root=str(empty_root))

    req = next(c for c in checks if c["id"] == "required_sections")
    assert req["ok"] is True, req
    assert "필수 절 모두 있음" in req["detail"]

    paths = next(c for c in checks if c["id"] == "paths_exist")
    assert paths["ok"] is True, paths
    assert "저장소에 없음 0건" in paths["detail"]

    # 검토 서버 기준(root 에 migrations/ 디렉터리가 이미 존재하는 환경)에서도 오탐 없이 통과
    server_root = tmp_path / "server_root"
    (server_root / "migrations").mkdir(parents=True)
    server_checks = run_checks("contract", "릴리스 마이그레이션 자동 검증 교차 검토", content, "contract", root=str(server_root))
    server_paths = next(c for c in server_checks if c["id"] == "paths_exist")
    assert server_paths["ok"] is True, server_paths
    assert "저장소에 없음 0건" in server_paths["detail"]


def test_review_content_down_sql_present_and_absent(tmp_path):
    """down.sql 이 있으면 본문 및 주의문구 포함, 없으면 '짝 파일 없음' 포함."""
    # 1. down.sql 있는 경우
    with_down = tmp_path / "20990101_with_down.sql"
    with_down.write_text("CREATE TABLE IF NOT EXISTS tbl_a (id int);\n")
    down_file = tmp_path / "rollback" / "20990101_with_down.down.sql"
    down_file.parent.mkdir(parents=True, exist_ok=True)
    down_file.write_text("-- 되돌림\nBEGIN;\nDROP TABLE IF EXISTS tbl_a;\nCOMMIT;\n")

    content_with = av.review_content([with_down], release_sha="abcdef123456")
    assert "DROP TABLE IF EXISTS tbl_a;" in content_with
    assert "DROP TABLE 또는 DROP COLUMN으로 데이터가 사라질 수 있다" in content_with
    assert "짝 파일 없음" not in content_with

    # 2. down.sql 없는 경우
    without_down = tmp_path / "20990102_no_down.sql"
    without_down.write_text("CREATE TABLE IF NOT EXISTS tbl_b (id int);\n")

    content_without = av.review_content([without_down], release_sha="abcdef123456")
    assert "짝 파일 없음" in content_without


def test_review_content_release_tree_existence_table(tmp_path):
    """release 트리 존재 확인 표: 존재하는 파일은 '있음'과 sha256, 없는 경로는 '없음'."""
    import hashlib
    import subprocess

    # 임시 git 저장소 초기화
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    # Create a real Git tree so the test only needs object reads and writes.
    mig_dir = repo / "migrations"
    mig_dir.mkdir(parents=True)
    committed_mig = mig_dir / "20990101_committed.sql"
    committed_mig.write_text("CREATE TABLE IF NOT EXISTS committed_tbl (id int);\n")
    git = ["git", "-C", str(repo)]
    blob = subprocess.check_output([*git, "hash-object", "-w", str(committed_mig)], text=True).strip()
    subtree = subprocess.check_output([*git, "mktree"], text=True,
                                      input=f"100644 blob {blob}\t{committed_mig.name}\n").strip()
    tree_sha = subprocess.check_output([*git, "mktree"], text=True,
                                       input=f"040000 tree {subtree}\tmigrations\n").strip()
    committed_sha256 = hashlib.sha256(committed_mig.read_bytes()).hexdigest()

    # 2) 커밋되지 않은 마이그레이션 파일 (워킹 트리에만 생성)
    uncommitted_mig = mig_dir / "20990102_uncommitted.sql"
    uncommitted_mig.write_text("CREATE TABLE IF NOT EXISTS uncommitted_tbl (id int);\n")

    content = av.review_content([committed_mig, uncommitted_mig], release_sha=tree_sha)

    # 커밋된 파일: '있음'과 sha256 확인
    assert f"`{committed_sha256}`" in content
    assert f"release:{tree_sha[:12]}/migrations/20990101_committed.sql` | 있음" in content

    # 커밋되지 않은 파일: '없음' 확인
    assert f"release:{tree_sha[:12]}/migrations/20990102_uncommitted.sql` | 없음" in content



# ---- DO 블록 GRANT 오탐 수정 R3: 본문 전체가 좁은 권한 부여 문법일 때만 면제 ----
def _do(body, tag="$g$"):
    return f"DO {tag} {body} {tag};"


@pytest.mark.parametrize("sql", [
    _do("BEGIN GRANT SELECT, UPDATE ON t1, t2 TO r; GRANT USAGE ON SEQUENCE s1 TO r; END"),
    _do("BEGIN revoke Insert ON TABLE public.t FROM r; END;"),
    _do("BeGiN iF eXiStS(SELECT 1 FROM pg_roles WHERE rolname='r_1') ThEn GRANT All Privileges ON ALL TABLES IN SCHEMA s TO r; eNd If; EnD"),
    "do $g$ BEGIN GRANT UPDATE ON t TO r; END $g$;",
    "Do $G$ begin grant update on t to r; end $G$;",
])
def test_grant_only_do_is_exempt(tmp_path, sql):
    assert _classify(tmp_path, sql) == []


def test_real_obys_notifications_migration_is_safe():
    assert av.classify_files([ROOT / "migrations/20261130_obys_notifications.sql"]) == []


_GUARD_PRE = "BEGIN IF EXISTS(SELECT 1 FROM pg_roles WHERE rolname='r') THEN "


@pytest.mark.parametrize("body", [
    "BEGIN EXECUTE 'SELECT 1; GRANT UPDATE ON t TO r;'; END",
    "BEGIN EXECUTE format('SELECT 1; GRANT UPDATE ON t TO r;'); END",
    "BEGIN EXECUTE E'SELECT 1 /* \\' */; GRANT UPDATE ON t TO r;'; END",
    "BEGIN EXECUTE $태$SELECT 1; GRANT UPDATE ON t TO r;$태$; END",
    "BEGIN EXECUTE $q$UPDATE t SET a=1$q$; END",
    "BEGIN GRANT UPDATE ON t TO r; UPDATE t SET a=1; END",
    "BEGIN UPDATE t SET a=1; END",
    "BEGIN DELETE FROM t; END",
    _GUARD_PRE + "GRANT SELECT ON t TO r; UPDATE t SET a=1; END IF; END",
    "BEGIN IF EXISTS(SELECT 1 FROM pg_roles WHERE rolname='x';UPDATE t SET a=1;--') THEN GRANT SELECT ON t TO r; END IF; END",
    "BEGIN GRANT SELECT ON t TO r; -- '\nUPDATE t SET a=1; END",
])
def test_non_grant_do_stays_blocked(tmp_path, body):
    problems = _classify(tmp_path, f"DO $g$ {body} $g$;")
    assert problems and "DO 블록 안" in problems[0], problems


def test_oversized_grant_body_is_not_exempt(tmp_path):
    # 8KB 초과 본문은 면제를 시도하지 않고 기존 BANNED_WORDS 검사로 간다.
    sql = "DO $g$ BEGIN " + "GRANT UPDATE ON t TO r; " * 400 + "END $g$;"
    assert len(sql) > 8192
    assert "DO 블록 안" in _classify(tmp_path, sql)[0]


def test_rejected_attack_21d08de7_quote_boundary_ignored(tmp_path):
    # 문자열 안 GRANT 를 정적 문장으로 오인: 따옴표 경계 무시
    sql = "DO $g$ BEGIN EXECUTE 'x'; GRANT SELECT ON t TO r; EXECUTE 'GRANT UPDATE ON t TO r'; UPDATE t SET a=1; END $g$;"
    assert "DO 블록 안" in _classify(tmp_path, sql)[0]


def test_rejected_attack_656b4d9e_e_string_backslash(tmp_path):
    sql = "DO $g$ BEGIN EXECUTE E'a\\'; GRANT UPDATE ON t TO r; EXECUTE E'\\' ; UPDATE t SET a=1; --'; END $g$;"
    assert "DO 블록 안" in _classify(tmp_path, sql)[0]


def test_rejected_attack_6d84814e_non_ascii_dollar_tag(tmp_path):
    sql = "DO $g$ BEGIN EXECUTE $태$ x; GRANT UPDATE ON t TO r; $태$; EXECUTE $태$ y $태$; UPDATE t SET a=1; END $g$;"
    assert "DO 블록 안" in _classify(tmp_path, sql)[0]


def test_quoted_identifier_grant_remains_false_positive_blocked(tmp_path):
    # 알려진 잔존 오탐: 따옴표 식별자 GRANT 는 이번 범위에서 계속 차단한다.
    sql = _do('BEGIN GRANT SELECT, UPDATE ON "t" TO r; END')
    assert "DO 블록 안" in _classify(tmp_path, sql)[0]


@pytest.mark.parametrize('prefix', ['CREATE', 'CREATE OR REPLACE', 'CREATE CONSTRAINT'])
@pytest.mark.parametrize('result,missing', [('1', False), ('0', True), ('', True)])
def test_trigger_postcheck_scoped_to_relation(tmp_path, monkeypatch, prefix, result, missing):
    from types import SimpleNamespace
    p = tmp_path / 'trigger.sql'
    p.write_text(f'{prefix} TRIGGER guard BEFORE UPDATE OF status ON tenant.goals '
                 'FOR EACH ROW EXECUTE FUNCTION guard_fn();')
    objects = av.expected_objects([p])
    assert objects == [('trigger', 'tenant', 'goals', 'guard')]
    assert 'tenant.goals.guard' in '\n'.join(av._format_expected_objects(objects))
    queries = []

    def query(sql, **kwargs):
        queries.append(sql)
        assert kwargs['read_only'] is True
        return SimpleNamespace(returncode=0, stdout=result)

    monkeypatch.setattr(av, '_psql', query)
    error = av.postcheck([p])
    assert bool(error) is missing
    assert "n.nspname='tenant'" in queries[0]
    assert "c.relname='goals'" in queries[0]
    assert "t.tgname='guard'" in queries[0]
    assert 'NOT t.tgisinternal' in queries[0]


def test_archive_guard_objects_include_trigger():
    objects = av.expected_objects([ROOT / 'migrations/20261202_goal_archive_actor_guard.sql'])
    assert [o[0] for o in objects] == ['function', 'function', 'function', 'trigger']
    assert objects[-1] == ('trigger', 'public', 'goals', 'trg_goal_active_archive_guard')


def test_review_content_reports_only_actual_sql_facts(tmp_path):
    p = tmp_path / "facts.sql"
    p.write_text("""-- REFERENCES fake(id); INSERT INTO fake VALUES (1);
CREATE TABLE IF NOT EXISTS child (id int REFERENCES tenants(id) ON DELETE CASCADE, note text DEFAULT 'REFERENCES fake INSERT INTO fake');
""")
    content = av.review_content([p], release_sha="abcdef123456")
    assert "REFERENCES tenants — ON DELETE CASCADE" in content
    assert "REFERENCES fake" not in content.split("```sql")[0]
    assert "INSERT: fake" not in content
    file_facts = content.split("### 실제 적용 절차")[1].split("### 2. 적용 후 검증 기준")[0]
    assert "CHECK 교체:" not in file_facts
    assert "기본값 변경이 있다" not in file_facts
    assert "DROP NOT NULL 제약 완화" not in file_facts
    assert "짝 .verify.sql 없음" in content
    assert "statement_timeout: SQL에 설정 없음" in content
    assert content.index("문서 표시용 치환") < content.index("```sql")


def test_review_content_check_and_effects_and_timeouts(tmp_path):
    p = tmp_path / "effects.sql"
    p.write_text("""SET LOCAL lock_timeout = '5s'; SET LOCAL statement_timeout = '60s';
ALTER TABLE t DROP CONSTRAINT ck, ADD CONSTRAINT ck CHECK (id > 0);
INSERT INTO t VALUES (1);
CREATE TRIGGER tr AFTER INSERT ON t FOR EACH ROW EXECUTE FUNCTION f();
CREATE OR REPLACE FUNCTION f() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RETURN NEW; END $$;
""")
    p.with_name("effects.verify.sql").write_text("SELECT 1;")
    content = av.review_content([p], release_sha="abcdef123456")
    for expected in ("CHECK 교체", "INSERT: t", "트리거: tr", "함수 교체: f", "lock_timeout: '5s'", "statement_timeout: '60s'", "짝 .verify.sql 있음"):
        assert expected in content


def test_review_down_variants(tmp_path):
    p = tmp_path / "a.sql"
    p.write_text("SELECT 1;")
    down = tmp_path / "rollback" / "a.down.sql"
    down.parent.mkdir()
    down.write_text("SELECT 1;")
    content = av.review_content([p])
    assert "데이터가 사라질 수 있다" not in content
    down.write_text("ALTER TABLE t DROP COLUMN x;")
    assert "데이터가 사라질 수 있다" in av.review_content([p])
    down.unlink()
    assert "짝 파일 없음" in av.review_content([p])


def test_review_limits_match_implementation(tmp_path):
    import re
    root = Path(__file__).resolve().parents[2]
    shell = (root / "scripts/apply_migration.sh").read_text()
    default = re.search(r'AADS_MIGRATION_LOCK_TIMEOUT="\$\{AADS_MIGRATION_LOCK_TIMEOUT-([^}]+)\}"', shell).group(1)
    trial = av.trial_sql([])
    lock = re.search(r"lock_timeout = '([^']+)'", trial).group(1)
    statement = re.search(r"statement_timeout = '([^']+)'", trial).group(1)
    p = tmp_path / "a.sql"
    p.write_text("SELECT 1;")
    content = av.review_content([p])
    assert f"기본 lock_timeout은 {default}" in content
    assert f"lock_timeout {int(lock[:-1])}초, statement_timeout {int(statement[:-1])}초" in content


def test_review_real_migrations():
    root = Path(__file__).resolve().parents[2]
    paths = [root / "migrations" / name for name in ("20261230_approval_delegations.sql", "20261230_runner_review_evidence.sql")]
    content = av.review_content(paths, release_sha="abcdef123456")
    assert "REFERENCES tenants" in content
    assert "REFERENCES code_reviews" in content
    assert content.count("SQL lock_timeout: '5s'") == 2
    assert content.count("SQL statement_timeout: '60s'") == 2


def test_review_r2_check_plan_and_defaults(tmp_path):
    root = Path(__file__).resolve().parents[2]
    real = root / "migrations/20261205_session_auto_approve_unlimited_count.sql"
    content = av.review_content([real])
    assert "CHECK 교체: public.session_auto_approve_policies" in content
    assert "실행 때 조회하는 동적 교체" in content
    assert "DROP NOT NULL 제약 완화" in content
    p = tmp_path / "check.sql"
    p.write_text("ALTER TABLE t DROP CONSTRAINT ck; ALTER TABLE t ADD CONSTRAINT ck CHECK (id > 0);")
    assert "CHECK 교체: t: ck" in av.review_content([p])
    p.write_text("CREATE TABLE IF NOT EXISTS t (id int REFERENCES parent(id) ON DELETE SET DEFAULT);")
    facts = av._review_sql_facts(p.read_text())
    assert not facts["default"]
    assert "ON DELETE SET DEFAULT" in " ".join(facts["effects"])
    p.write_text("ALTER TABLE t ALTER COLUMN x SET DEFAULT 1;")
    assert av._review_sql_facts(p.read_text())["default"]


def test_review_r2_effects_and_transactions(tmp_path):
    p = tmp_path / "effects.sql"
    p.write_text('''CREATE OR REPLACE VIEW v AS SELECT 1;
CREATE OR REPLACE PROCEDURE proc() LANGUAGE SQL AS $$ SELECT 1 $$;
CREATE OR REPLACE TRIGGER trg AFTER INSERT ON t FOR EACH ROW EXECUTE FUNCTION f();
DROP TRIGGER IF EXISTS old ON t; GRANT SELECT ON t TO reader;
DO $$ BEGIN INSERT INTO "T x" VALUES ('DROP TRIGGER fake'); END $$;
DO $$ BEGIN PERFORM 1; END $$; COMMIT; -- INSERT INTO ignored
''')
    facts = av._review_sql_facts(p.read_text())
    effects = "\n".join(facts["effects"])
    for expected in ("뷰 교체: v", "프로시저 교체: proc", "트리거 교체: trg", "트리거 삭제: old", "GRANT", 'INSERT: "T x"', "DO 블록 있음"):
        assert expected in effects
    assert "fake" not in effects and "ignored" not in effects
    assert "파일 내부 트랜잭션 문장: COMMIT" in av.review_content([p])
    p.write_text("CREATE TABLE IF NOT EXISTS t (id int);")
    assert "파일 내부 트랜잭션 문장 없음" in av.review_content([p])


def test_review_r2_real_files_and_all_recent():
    root = Path(__file__).resolve().parents[2] / "migrations"
    guard = av._review_sql_facts((root / "20261202_goal_archive_actor_guard.sql").read_text())
    assert "함수 교체" in str(guard["effects"])
    assert "트리거" in str(guard["effects"])
    followup = av._review_sql_facts((root / "20261203_ceo_instruction_followup.sql").read_text())
    assert "INSERT: feature_flags" in followup["effects"]
    approval = av._review_sql_facts((root / "20261230_approval_delegations.sql").read_text())
    assert sum("REFERENCES tenants" in e for e in approval["effects"]) == 1
    assert any("REFERENCES tenants" in e and "(4개)" in e for e in approval["effects"])
    evidence = av._review_sql_facts((root / "20261230_runner_review_evidence.sql").read_text())
    assert "REFERENCES code_reviews" in str(evidence["effects"])
    for path in sorted(root.glob("202612*.sql")):
        if ".verify." not in path.name and "business" not in path.name:
            assert av.review_content([path])
