-- 웹 푸시 서명키는 서버 전체가 공유하므로 키와 상태 표에 tenant_id를 두지 않는다.
-- 행위자의 테넌트는 감사 표에만 기록한다.
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

CREATE TABLE IF NOT EXISTS web_push_vapid_keys (
    key_id TEXT PRIMARY KEY CHECK (key_id ~ '^[0-9a-f]{16}$'),
    public_key TEXT NOT NULL UNIQUE,
    source TEXT NOT NULL CHECK (source IN ('environment', 'managed')),
    status TEXT NOT NULL CHECK (status IN ('candidate', 'current', 'legacy', 'destroyed')),
    is_leaked BOOLEAN NOT NULL DEFAULT FALSE,
    encrypted_private_key TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    activated_at TIMESTAMPTZ,
    created_by TEXT NOT NULL,
    CONSTRAINT web_push_vapid_key_storage CHECK (
        (source = 'environment' AND encrypted_private_key IS NULL)
        OR (source = 'managed' AND (status = 'destroyed' OR NULLIF(btrim(encrypted_private_key), '') IS NOT NULL))
    ),
    CONSTRAINT web_push_vapid_key_leaked_current CHECK (NOT is_leaked OR status <> 'current')
);

CREATE UNIQUE INDEX IF NOT EXISTS web_push_vapid_one_current
    ON web_push_vapid_keys (status) WHERE status = 'current';
CREATE UNIQUE INDEX IF NOT EXISTS web_push_vapid_one_candidate
    ON web_push_vapid_keys (status) WHERE status = 'candidate' AND NOT is_leaked;

CREATE TABLE IF NOT EXISTS web_push_key_state (
    singleton BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK (singleton),
    revision BIGINT NOT NULL DEFAULT 1 CHECK (revision >= 1)
);
INSERT INTO web_push_key_state (singleton) VALUES (TRUE) ON CONFLICT DO NOTHING;

CREATE TABLE IF NOT EXISTS web_push_key_audit_logs (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id UUID NOT NULL,
    actor_user_id TEXT NOT NULL,
    client_ip INET,
    action TEXT NOT NULL,
    key_id TEXT CHECK (key_id ~ '^[0-9a-f]{16}$'),
    outcome TEXT NOT NULL CHECK (outcome IN ('success', 'rejected')),
    reason TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
);

CREATE OR REPLACE FUNCTION web_push_key_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP <> 'UPDATE' OR TG_TABLE_NAME = 'web_push_key_audit_logs' THEN
        RAISE EXCEPTION 'web_push_key_history_protected' USING ERRCODE = '23514';
    END IF;
    IF OLD.key_id <> NEW.key_id OR OLD.public_key <> NEW.public_key OR OLD.source <> NEW.source
       OR (OLD.is_leaked AND NOT NEW.is_leaked) THEN
        RAISE EXCEPTION 'web_push_key_identity_protected' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS web_push_vapid_preserve ON web_push_vapid_keys;
CREATE TRIGGER web_push_vapid_preserve BEFORE DELETE OR TRUNCATE ON web_push_vapid_keys
    FOR EACH STATEMENT EXECUTE FUNCTION web_push_key_guard();
DROP TRIGGER IF EXISTS web_push_vapid_guard_update ON web_push_vapid_keys;
CREATE TRIGGER web_push_vapid_guard_update BEFORE UPDATE ON web_push_vapid_keys
    FOR EACH ROW EXECUTE FUNCTION web_push_key_guard();
DROP TRIGGER IF EXISTS web_push_state_preserve ON web_push_key_state;
CREATE TRIGGER web_push_state_preserve BEFORE DELETE OR TRUNCATE ON web_push_key_state
    FOR EACH STATEMENT EXECUTE FUNCTION web_push_key_guard();
DROP TRIGGER IF EXISTS web_push_audit_append_only ON web_push_key_audit_logs;
CREATE TRIGGER web_push_audit_append_only BEFORE UPDATE OR DELETE OR TRUNCATE ON web_push_key_audit_logs
    FOR EACH STATEMENT EXECUTE FUNCTION web_push_key_guard();
