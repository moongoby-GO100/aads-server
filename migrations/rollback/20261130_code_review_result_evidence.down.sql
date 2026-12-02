-- 자동 실행 대상 아님. CEO 승인 후 운영 절차에서 수동 실행한다.
-- 수동 실행 예: `psql -v ON_ERROR_STOP=1 -f <파일>` (BEGIN/COMMIT 이 파일 안에 있다)
-- 표식 일치일 때만 지우는 이유: 열의 COMMENT 가 'aads-migration:20261130_code_review_result_evidence' 인 경우에만
--   이 마이그레이션이 만든 열이다. 표식이 다르거나 없으면(NULL 포함) 다른 곳에서 만든 열일 수 있어
--   데이터 보호를 위해 RAISE EXCEPTION 으로 중단하고 열·기록을 모두 유지한다.
-- 기록을 함께 지우는 이유: 열이 없는데 schema_migrations 에 '적용됨' 으로 남으면 재배포가 열을 다시 만들지 않는다.
--   기록 filename 은 scripts/apply_migration.sh 의 migration_name 값(저장소 루트 기준 상대경로)이다.
-- 기록만 남은 경우(열 없음 + 기록 있음): 지울 데이터가 없으므로 그 기록 1건만 DELETE 한다.
--   다음 배포에서 정방향이 다시 적용될 수 있다. 열도 기록도 없으면 NOTICE 후 종료한다.
-- 열 데이터가 삭제되므로 표식 일치 경로 실행 전 백업과 API/러너 호환성 확인이 필요하다.
BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '30s';
DO $$
DECLARE
    v_exists boolean;
    v_comment text;
    v_has_record boolean;
BEGIN
    SELECT EXISTS (
        SELECT 1 FROM information_schema.columns
         WHERE table_schema = 'public'
           AND table_name = 'code_review_requests'
           AND column_name = 'result_evidence'
    ) INTO v_exists;

    IF NOT v_exists THEN
        SELECT EXISTS (
            SELECT 1 FROM schema_migrations
             WHERE filename = 'migrations/20261130_code_review_result_evidence.sql'
        ) INTO v_has_record;
        IF v_has_record THEN
            RAISE NOTICE 'column absent but migration record present; deleting record only';
            DELETE FROM schema_migrations WHERE filename = 'migrations/20261130_code_review_result_evidence.sql';
        ELSE
            RAISE NOTICE 'column absent and no migration record; nothing to do';
        END IF;
        RETURN;
    END IF;

    SELECT col_description('public.code_review_requests'::regclass, a.attnum)
      INTO v_comment
      FROM pg_attribute a
     WHERE a.attrelid = 'public.code_review_requests'::regclass
       AND a.attname = 'result_evidence'
       AND NOT a.attisdropped;

    IF v_comment IS DISTINCT FROM 'aads-migration:20261130_code_review_result_evidence' THEN
        RAISE EXCEPTION 'result_evidence ownership marker mismatch (comment=%); refusing to drop', v_comment;
    END IF;

    ALTER TABLE public.code_review_requests DROP COLUMN result_evidence;
    DELETE FROM schema_migrations WHERE filename = 'migrations/20261130_code_review_result_evidence.sql';
END;
$$;
COMMIT;
