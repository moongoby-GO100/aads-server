-- 웹 푸시 서명키는 서버 전체가 공유하므로 키와 상태 표에 tenant_id를 두지 않는다.
DO $$
BEGIN
    IF (SELECT count(*) FROM web_push_key_state WHERE singleton AND revision >= 1) <> 1
       OR (SELECT count(*) FROM web_push_key_state) <> 1 THEN
        RAISE EXCEPTION 'web_push_key_state_invalid';
    END IF;
    IF (SELECT count(*) FROM web_push_vapid_keys WHERE status = 'current') > 1
       OR (SELECT count(*) FROM web_push_vapid_keys WHERE status = 'candidate' AND NOT is_leaked) > 1
       OR EXISTS (SELECT 1 FROM web_push_vapid_keys WHERE is_leaked AND status = 'current') THEN
        RAISE EXCEPTION 'web_push_vapid_key_status_invalid';
    END IF;
    IF (SELECT count(*) FROM pg_index
         WHERE indrelid = 'web_push_vapid_keys'::regclass AND indisunique AND indisvalid
           AND indpred IS NOT NULL
           AND indexrelid IN ('web_push_vapid_one_candidate'::regclass, 'web_push_vapid_one_current'::regclass)) <> 2
       OR (SELECT count(*) FROM pg_constraint WHERE conrelid = 'web_push_vapid_keys'::regclass
           AND convalidated AND conname IN ('web_push_vapid_key_storage', 'web_push_vapid_key_leaked_current')) <> 2 THEN
        RAISE EXCEPTION 'web_push_vapid_constraints_missing';
    END IF;
    IF (SELECT count(*) FROM pg_trigger WHERE tgenabled IN ('O', 'A')
        AND tgfoid = 'web_push_key_guard()'::regprocedure
        AND (tgrelid, tgname) IN (
            ('web_push_vapid_keys'::regclass, 'web_push_vapid_preserve'),
            ('web_push_vapid_keys'::regclass, 'web_push_vapid_guard_update'),
            ('web_push_key_state'::regclass, 'web_push_state_preserve'),
            ('web_push_key_audit_logs'::regclass, 'web_push_audit_append_only')
        )) <> 4 THEN
        RAISE EXCEPTION 'web_push_key_guards_missing';
    END IF;
    IF EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid IN ('web_push_vapid_keys'::regclass, 'web_push_key_state'::regclass)
                 AND attname = 'tenant_id' AND NOT attisdropped)
       OR EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'web_push_key_audit_logs'::regclass AND contype = 'f') THEN
        RAISE EXCEPTION 'web_push_key_scope_invalid';
    END IF;
    PERFORM vapid_key_id FROM app_push_subscriptions LIMIT 0;
END;
$$;
