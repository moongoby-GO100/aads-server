-- 자동 실행 대상 아님. 수동 실행: `psql -v ON_ERROR_STOP=1 -f <파일>` (BEGIN/COMMIT 이 파일 안에 있다)
-- 열 3개가 모두 없으면 기록만 삭제, 1~2개만 있으면 부분 상태이므로 중단,
-- 3개 모두 표식 'aads-migration:20261201_runner_reasoning_effort' 일 때만 제약·열을 지우고 기록을 삭제한다.
-- 데이터가 삭제되므로 실행 전 백업과 API/러너 호환성 확인이 필요하다.
BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '30s';
DO $$
DECLARE
    v_col text;
    v_present int := 0;
    v_comment text;
    v_attnum smallint;
    v_conkey smallint[];
    v_con_exists boolean;
BEGIN
    SELECT count(*) INTO v_present
      FROM information_schema.columns
     WHERE table_schema = 'public' AND table_name = 'pipeline_jobs'
       AND column_name IN ('reasoning_effort_requested', 'reasoning_effort_source', 'reasoning_effort_applied');

    IF v_present = 0 THEN
        RAISE NOTICE 'columns absent; deleting migration record only';
        DELETE FROM schema_migrations WHERE filename = 'migrations/20261201_runner_reasoning_effort.sql';
        RETURN;
    ELSIF v_present < 3 THEN
        RAISE EXCEPTION 'partial state: only % of 3 reasoning_effort columns present; refusing to drop', v_present;
    ELSE
        FOREACH v_col IN ARRAY ARRAY['reasoning_effort_requested', 'reasoning_effort_source', 'reasoning_effort_applied'] LOOP
            SELECT col_description('public.pipeline_jobs'::regclass, a.attnum) INTO v_comment
              FROM pg_attribute a
             WHERE a.attrelid = 'public.pipeline_jobs'::regclass AND a.attname = v_col AND NOT a.attisdropped;
            IF v_comment IS DISTINCT FROM 'aads-migration:20261201_runner_reasoning_effort' THEN
                RAISE EXCEPTION '% ownership marker mismatch (comment=%); refusing to drop', v_col, v_comment;
            END IF;
        END LOOP;

        SELECT a.attnum INTO v_attnum
          FROM pg_attribute a
         WHERE a.attrelid = 'public.pipeline_jobs'::regclass
           AND a.attname = 'reasoning_effort_source' AND NOT a.attisdropped;

        SELECT c.conkey INTO v_conkey
          FROM pg_constraint c
         WHERE c.conname = 'pipeline_jobs_reasoning_effort_source_check'
           AND c.conrelid = 'public.pipeline_jobs'::regclass;
        v_con_exists := FOUND;

        IF v_con_exists THEN
            IF v_conkey IS NULL OR NOT (v_conkey IS NOT DISTINCT FROM ARRAY[v_attnum]) THEN
                RAISE EXCEPTION 'constraint pipeline_jobs_reasoning_effort_source_check conkey mismatch (%); refusing to drop', v_conkey;
            END IF;
            ALTER TABLE public.pipeline_jobs DROP CONSTRAINT pipeline_jobs_reasoning_effort_source_check;
        END IF;

        ALTER TABLE public.pipeline_jobs DROP COLUMN reasoning_effort_applied;
        ALTER TABLE public.pipeline_jobs DROP COLUMN reasoning_effort_source;
        ALTER TABLE public.pipeline_jobs DROP COLUMN reasoning_effort_requested;
        DELETE FROM schema_migrations WHERE filename = 'migrations/20261201_runner_reasoning_effort.sql';
    END IF;
END;
$$;
COMMIT;
