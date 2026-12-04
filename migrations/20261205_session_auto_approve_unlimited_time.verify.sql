-- apply_migration.sh가 COMMIT 전에 실행한다. 검증 실패 시 트랜잭션은 롤백된다.
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_attribute
         WHERE attrelid = 'public.session_auto_approve_policies'::regclass
           AND attname = 'expires_at' AND atttypid = 'timestamp with time zone'::regtype
           AND NOT attnotnull AND NOT attisdropped
    ) THEN
        RAISE EXCEPTION 'VERIFY_FAIL 20261205: expires_at must be a nullable timestamptz';
    END IF;
END $$;

SELECT 'VERIFY_OK' AS verification_status;
