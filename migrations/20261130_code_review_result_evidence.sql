-- 실행 주체: deploy.sh 의 schema_migrations 단계가 scripts/apply_migration.sh 를 통해 실행한다.
-- scripts/apply_migration.sh 는 이 파일, 적용 기록, verify.sql 을 하나의 트랜잭션으로 감싼다.
-- 영향: public.code_review_requests 에 nullable JSONB 열만 추가한다. 기본값이 없어 행 재작성은 없다.
-- 제한: 같은 트랜잭션에서 lock_timeout 5초, statement_timeout 30초를 적용한다.
-- 실패: 열 정의 검증 또는 SQL 실행 실패 시 전체 트랜잭션과 적용 기록이 롤백되고 배포가 중단된다. 부분 데이터 변화는 없다.
-- 수동 복구: 배포 로그와 schema_migrations 를 확인한 뒤 원인을 바로잡고 CEO 승인된 배포에서 재시도한다.
-- 자동 적용 코드(migrations_auto_apply_baseline.txt)에 이 파일이 없어 현재 코드상 기존 적용 기록 대상이 아니다.
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '30s';

ALTER TABLE public.code_review_requests
    ADD COLUMN IF NOT EXISTS result_evidence JSONB;

DO $$
DECLARE
    v_data_type text;
    v_is_nullable text;
    v_column_default text;
BEGIN
    SELECT data_type, is_nullable, column_default
      INTO v_data_type, v_is_nullable, v_column_default
      FROM information_schema.columns
     WHERE table_schema = 'public'
       AND table_name = 'code_review_requests'
       AND column_name = 'result_evidence';

    IF NOT FOUND
       OR v_data_type IS DISTINCT FROM 'jsonb'
       OR v_is_nullable IS DISTINCT FROM 'YES'
       OR v_column_default IS NOT NULL THEN
        RAISE EXCEPTION 'public.code_review_requests.result_evidence must be nullable jsonb with no default (type=%, nullable=%, default=%)',
            v_data_type, v_is_nullable, v_column_default;
    END IF;
END;
$$;
