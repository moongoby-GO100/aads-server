DO $$
BEGIN
    IF (SELECT count(*) FROM pg_attribute
         WHERE attrelid IN ('managed_keys'::regclass, 'managed_key_versions'::regclass,
                            'managed_key_audit_logs'::regclass)
           AND attname = 'tenant_id' AND attnotnull) <> 3
       OR NOT EXISTS (SELECT 1 FROM pg_index WHERE indexrelid = 'managed_key_one_current'::regclass
                      AND indisunique AND indisvalid AND indpred IS NOT NULL)
       OR (SELECT count(*) FROM pg_trigger WHERE tgenabled IN ('O', 'A') AND
           (tgrelid, tgname) IN (('managed_keys'::regclass, 'managed_key_guard_update'),
              ('managed_key_versions'::regclass, 'managed_key_version_guard_write'),
              ('managed_key_audit_logs'::regclass, 'managed_key_audit_immutable'))) <> 3 THEN
        RAISE EXCEPTION 'managed keys schema verification failed';
    END IF;
END $$;
