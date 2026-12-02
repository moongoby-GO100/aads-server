-- 실행 주체: deploy.sh 의 schema_migrations 단계가 scripts/apply_migration.sh 를 통해 실행한다.
-- scripts/apply_migration.sh 는 이 파일, 적용 기록, verify.sql 을 하나의 트랜잭션으로 감싼다.
-- 영향: public.code_review_requests 에 nullable JSONB 열 result_evidence 만 추가한다. 기본값이 없어 행 재작성은 없다.
--       추가한 열에는 COMMENT 표식 'aads-migration:20261130_code_review_result_evidence' 를 남긴다(롤백이 소유를 증명하는 근거).
-- 제한: 같은 트랜잭션에서 lock_timeout 5초, statement_timeout 30초를 적용한다.
--       열이 이미 있으면 소유 증명이 불가능하므로 적용을 거부한다(IF NOT EXISTS 를 쓰지 않는다).
-- 실패: 사전 존재 열, 열 정의 불일치, 표식 불일치, SQL 실행 실패 시 전체 트랜잭션과 적용 기록이 롤백되고 배포가 중단된다. 부분 데이터 변화는 없다.
-- 수동 복구: 배포 로그와 schema_migrations 를 확인한다. 열이 사전에 존재해 거부된 경우 그 열의 출처를 확인한 뒤
--            CEO 승인 하에 처리(예: 직접 표식 COMMENT 부여 또는 열 정리)하고 배포에서 재시도한다.
-- 롤백: migrations/rollback/20261130_code_review_result_evidence.down.sql (수동 실행 전용).
--       표식이 일치하는 열만 지우고 적용 기록 1건도 함께 지운다.
-- 자동 적용 코드(migrations_auto_apply_baseline.txt)에 이 파일이 없어 현재 코드상 기존 적용 기록 대상이 아니다.
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '30s';

DO $$
BEGIN
    IF EXISTS (
        SELECT 1
          FROM information_schema.columns
         WHERE table_schema = 'public'
           AND table_name = 'code_review_requests'
           AND column_name = 'result_evidence'
    ) THEN
        RAISE EXCEPTION 'public.code_review_requests.result_evidence already exists; ownership cannot be proven, refusing to apply';
    END IF;
END;
$$;

ALTER TABLE public.code_review_requests ADD COLUMN result_evidence JSONB;
COMMENT ON COLUMN public.code_review_requests.result_evidence IS 'aads-migration:20261130_code_review_result_evidence';

DO $$
DECLARE
    v_data_type text;
    v_is_nullable text;
    v_column_default text;
    v_comment text;
BEGIN
    SELECT data_type, is_nullable, column_default
      INTO v_data_type, v_is_nullable, v_column_default
      FROM information_schema.columns
     WHERE table_schema = 'public'
       AND table_name = 'code_review_requests'
       AND column_name = 'result_evidence';

    IF v_data_type IS NULL
       OR v_data_type IS DISTINCT FROM 'jsonb'
       OR v_is_nullable IS DISTINCT FROM 'YES'
       OR v_column_default IS NOT NULL THEN
        RAISE EXCEPTION 'public.code_review_requests.result_evidence must be nullable jsonb with no default (type=%, nullable=%, default=%)',
            v_data_type, v_is_nullable, v_column_default;
    END IF;

    SELECT col_description('public.code_review_requests'::regclass, a.attnum)
      INTO v_comment
      FROM pg_attribute a
     WHERE a.attrelid = 'public.code_review_requests'::regclass
       AND a.attname = 'result_evidence'
       AND NOT a.attisdropped;

    IF v_comment IS DISTINCT FROM 'aads-migration:20261130_code_review_result_evidence' THEN
        RAISE EXCEPTION 'result_evidence ownership marker mismatch (comment=%)', v_comment;
    END IF;
END;
$$;
