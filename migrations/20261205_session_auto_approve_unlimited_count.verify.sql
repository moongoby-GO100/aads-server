-- apply_migration.sh가 COMMIT 전에 실행한다. 카탈로그 검증이 실패하면 전부 롤백된다.
DO $$
DECLARE
    policy_table regclass := 'public.session_auto_approve_policies'::regclass;
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_attribute
         WHERE attrelid = policy_table AND attname = 'max_count'
           AND atttypid = 'integer'::regtype AND NOT attnotnull AND NOT attisdropped
    ) THEN
        RAISE EXCEPTION 'VERIFY_FAIL 20261205: max_count must be a nullable integer';
    END IF;

    IF (SELECT count(DISTINCT pg_get_constraintdef(oid, true)) FROM pg_catalog.pg_constraint
         WHERE conrelid = policy_table AND contype = 'c' AND convalidated
           AND pg_get_constraintdef(oid, true) IN (
               'CHECK (max_count IS NULL OR (max_count = ANY (ARRAY[20, 50, 100])))',
               'CHECK (used_count >= 0 AND (max_count IS NULL OR used_count <= max_count))')) <> 2 THEN
        RAISE EXCEPTION 'VERIFY_FAIL 20261205: unlimited policy CHECK constraints are missing or invalid';
    END IF;
END $$;

SELECT 'VERIFY_OK' AS verification_status;
