-- 키 보관 전용. 기존 비밀값을 복사하거나 런타임에서 참조하지 않는다.
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

CREATE TABLE IF NOT EXISTS managed_keys (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id uuid NOT NULL,
    alias text NOT NULL CHECK (alias ~ '^[a-z][a-z0-9-]{2,62}$'),
    display_name text NOT NULL,
    kind text NOT NULL CHECK (kind IN ('internal_generated', 'external_registered', 'protected_reference')),
    provider text NOT NULL,
    purpose text NOT NULL,
    owner_label text NOT NULL,
    usage_note text,
    reference_label text,
    status text NOT NULL DEFAULT 'disabled' CHECK (status IN ('active', 'disabled', 'revoked')),
    revision integer NOT NULL DEFAULT 1 CHECK (revision > 0),
    current_version integer,
    expires_at timestamptz,
    revoked_reason text CHECK (revoked_reason IN ('rotated_out', 'leaked', 'no_longer_needed', 'other')),
    created_by text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, alias),
    UNIQUE (tenant_id, id),
    CHECK ((status = 'revoked') = (revoked_reason IS NOT NULL)),
    CHECK ((kind = 'protected_reference' AND reference_label IS NOT NULL AND current_version IS NULL)
        OR (kind <> 'protected_reference' AND reference_label IS NULL
            AND current_version IS NOT NULL AND current_version > 0))
);

CREATE TABLE IF NOT EXISTS managed_key_versions (
    tenant_id uuid NOT NULL,
    key_id uuid NOT NULL,
    version integer NOT NULL CHECK (version > 0),
    encrypted_value text,
    state text NOT NULL CHECK (state IN ('current', 'retired', 'destroyed')),
    created_by text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    retired_at timestamptz,
    destroyed_at timestamptz,
    PRIMARY KEY (tenant_id, key_id, version),
    FOREIGN KEY (tenant_id, key_id) REFERENCES managed_keys (tenant_id, id),
    CHECK ((state = 'destroyed') = (encrypted_value IS NULL)),
    CHECK ((state = 'destroyed') = (destroyed_at IS NOT NULL)),
    CHECK (state <> 'retired' OR retired_at IS NOT NULL)
);
CREATE UNIQUE INDEX IF NOT EXISTS managed_key_one_current
    ON managed_key_versions (tenant_id, key_id) WHERE state = 'current';

CREATE TABLE IF NOT EXISTS managed_key_audit_logs (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id uuid NOT NULL,
    key_id uuid,
    alias text,
    action text NOT NULL,
    outcome text NOT NULL CHECK (outcome IN ('success', 'rejected')),
    reason text NOT NULL,
    actor_user_id text NOT NULL,
    client_ip text,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX IF NOT EXISTS managed_key_audit_history
    ON managed_key_audit_logs (tenant_id, key_id, created_at DESC);

CREATE OR REPLACE FUNCTION managed_key_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.status = 'revoked' OR NEW.kind <> OLD.kind
       OR NEW.tenant_id <> OLD.tenant_id OR NEW.id <> OLD.id THEN
        RAISE EXCEPTION 'immutable managed key' USING ERRCODE = '23514';
    END IF;
    IF NEW.status = 'revoked' AND EXISTS (
        SELECT 1 FROM managed_key_versions WHERE tenant_id = OLD.tenant_id
            AND key_id = OLD.id AND state <> 'destroyed'
    ) THEN
        RAISE EXCEPTION 'undestroyed managed key versions' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END $$;
CREATE OR REPLACE TRIGGER managed_key_guard_update BEFORE UPDATE ON managed_keys
    FOR EACH ROW EXECUTE FUNCTION managed_key_guard();

CREATE OR REPLACE FUNCTION managed_key_version_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'UPDATE' AND (
        OLD.state = 'destroyed' OR (OLD.state = 'retired' AND NEW.state <> 'destroyed')
        OR (NEW.tenant_id, NEW.key_id, NEW.version) <> (OLD.tenant_id, OLD.key_id, OLD.version)
        OR NEW.state = 'current'
    ) THEN
        RAISE EXCEPTION 'immutable managed key version' USING ERRCODE = '23514';
    END IF;
    PERFORM 1 FROM managed_keys WHERE tenant_id = NEW.tenant_id AND id = NEW.key_id
        AND kind <> 'protected_reference' AND status <> 'revoked' FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'managed key cannot hold versions' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END $$;
CREATE OR REPLACE TRIGGER managed_key_version_guard_write BEFORE INSERT OR UPDATE ON managed_key_versions
    FOR EACH ROW EXECUTE FUNCTION managed_key_version_guard();

CREATE OR REPLACE FUNCTION managed_key_audit_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'managed key audit is append only' USING ERRCODE = '23514';
END $$;
CREATE OR REPLACE TRIGGER managed_key_audit_immutable BEFORE UPDATE OR DELETE OR TRUNCATE ON managed_key_audit_logs
    FOR EACH STATEMENT EXECUTE FUNCTION managed_key_audit_append_only();
