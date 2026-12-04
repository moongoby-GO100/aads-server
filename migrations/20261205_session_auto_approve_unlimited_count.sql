-- 대상: public.session_auto_approve_policies.max_count 및 승인 건수 CHECK 2개.
-- 조건: 기존 정책 테이블이 있어야 한다. 릴리스 승인 경로에서 적용한다.
-- 롤백: NULL 정책을 유한 정책으로 갱신한 뒤 기존 CHECK와 NOT NULL을 복원한다.
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

ALTER TABLE public.session_auto_approve_policies ALTER COLUMN max_count DROP NOT NULL;

DO $$
DECLARE
    max_count_check name;
    used_count_check name;
BEGIN
    -- 적용된 제약의 이름을 조회하고, 기존 또는 재실행 시의 정의와 일치하는 제약만 교체한다.
    SELECT conname INTO STRICT max_count_check
      FROM pg_catalog.pg_constraint
     WHERE conrelid = 'public.session_auto_approve_policies'::regclass AND contype = 'c'
       AND pg_get_constraintdef(oid, true) IN (
           'CHECK (max_count = ANY (ARRAY[20, 50, 100]))',
           'CHECK (max_count IS NULL OR (max_count = ANY (ARRAY[20, 50, 100])))');

    SELECT conname INTO STRICT used_count_check
      FROM pg_catalog.pg_constraint
     WHERE conrelid = 'public.session_auto_approve_policies'::regclass AND contype = 'c'
       AND pg_get_constraintdef(oid, true) IN (
           'CHECK (used_count >= 0 AND used_count <= max_count)',
           'CHECK (used_count >= 0 AND (max_count IS NULL OR used_count <= max_count))');

    EXECUTE format(
        'ALTER TABLE public.session_auto_approve_policies
             DROP CONSTRAINT IF EXISTS %1$I,
             DROP CONSTRAINT IF EXISTS %2$I,
             ADD CONSTRAINT %1$I CHECK (max_count IS NULL OR max_count IN (20, 50, 100)),
             ADD CONSTRAINT %2$I CHECK (used_count >= 0 AND (max_count IS NULL OR used_count <= max_count))',
        max_count_check, used_count_check);
END $$;
