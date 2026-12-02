-- 실행 주체: deploy.sh 의 schema_migrations 단계(scripts/apply_migration.sh)가 BEGIN; 으로 감싸 실행한다.
--   그래서 아래 SET LOCAL 이 유효하며, 이 파일에는 BEGIN/COMMIT 을 넣지 않는다.
-- 영향: pipeline_jobs 에 nullable 열 reasoning_effort_requested / reasoning_effort_applied 와
--       DEFAULT 'default' 열 reasoning_effort_source 를 추가한다. CHECK 제약은 NOT VALID 로 붙여 기존 행 전체 스캔을 하지 않는다.
-- 제한: lock_timeout 5초, statement_timeout 30초(트랜잭션 로컬).
-- 소유: 추가한 열에는 COMMENT 표식 'aads-migration:20261201_runner_reasoning_effort' 를 남긴다.
--       이미 있는 열은 표식이 같을 때만 통과, 아니면 RAISE EXCEPTION(남의 열을 우리 것으로 삼지 않는다).
-- 후속: 제약 검증은 migrations/deferred/20261202_runner_reasoning_effort_validate.sql (자동 적용 아님, 수동 실행).
-- 롤백: migrations/rollback/20261201_runner_reasoning_effort.down.sql (수동 실행 전용).
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '30s';

DO $$
DECLARE
    v_col text;
    v_comment text;
BEGIN
    FOREACH v_col IN ARRAY ARRAY['reasoning_effort_requested', 'reasoning_effort_source', 'reasoning_effort_applied'] LOOP
        IF EXISTS (
            SELECT 1 FROM information_schema.columns
             WHERE table_schema = 'public' AND table_name = 'pipeline_jobs' AND column_name = v_col
        ) THEN
            SELECT col_description('public.pipeline_jobs'::regclass, a.attnum)
              INTO v_comment
              FROM pg_attribute a
             WHERE a.attrelid = 'public.pipeline_jobs'::regclass
               AND a.attname = v_col
               AND NOT a.attisdropped;
            IF v_comment IS DISTINCT FROM 'aads-migration:20261201_runner_reasoning_effort' THEN
                RAISE EXCEPTION 'pipeline_jobs.% already exists without ownership marker (comment=%); refusing to adopt', v_col, v_comment;
            END IF;
        END IF;
    END LOOP;
END;
$$;

ALTER TABLE public.pipeline_jobs ADD COLUMN IF NOT EXISTS reasoning_effort_requested VARCHAR;
ALTER TABLE public.pipeline_jobs ADD COLUMN IF NOT EXISTS reasoning_effort_source VARCHAR DEFAULT 'default';
ALTER TABLE public.pipeline_jobs ADD COLUMN IF NOT EXISTS reasoning_effort_applied JSONB;

COMMENT ON COLUMN public.pipeline_jobs.reasoning_effort_requested IS 'aads-migration:20261201_runner_reasoning_effort';
COMMENT ON COLUMN public.pipeline_jobs.reasoning_effort_source IS 'aads-migration:20261201_runner_reasoning_effort';
COMMENT ON COLUMN public.pipeline_jobs.reasoning_effort_applied IS 'aads-migration:20261201_runner_reasoning_effort';

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
         WHERE conname = 'pipeline_jobs_reasoning_effort_source_check'
           AND conrelid = 'public.pipeline_jobs'::regclass
    ) THEN
        ALTER TABLE public.pipeline_jobs
            ADD CONSTRAINT pipeline_jobs_reasoning_effort_source_check
            CHECK (reasoning_effort_source IN ('explicit', 'session', 'default')) NOT VALID;
    END IF;
END;
$$;

DO $$
DECLARE
    v_default text;
BEGIN
    SELECT column_default INTO v_default
      FROM information_schema.columns
     WHERE table_schema = 'public' AND table_name = 'pipeline_jobs' AND column_name = 'reasoning_effort_source';
    IF v_default IS DISTINCT FROM '''default''::character varying' THEN
        RAISE EXCEPTION 'reasoning_effort_source default mismatch (got %)', v_default;
    END IF;
END;
$$;
