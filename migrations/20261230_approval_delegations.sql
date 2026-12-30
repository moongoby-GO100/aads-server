-- 추가형 전용 비파괴 멱등 마이그레이션: 민감 권한 한정 사전 위임 원장, 긴급 중지 버전, 멱등 예약/소비 장부 및 감사 로그.
-- 내부 BEGIN/COMMIT 없음(적용기 단일 트랜잭션 사용). 운영 DB 직접 실행 금지(릴리스 승인 경로 전용).
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

CREATE TABLE IF NOT EXISTS approval_delegation_ledgers (
    tenant_id uuid PRIMARY KEY REFERENCES tenants(id),
    paused boolean NOT NULL DEFAULT false,
    version_no bigint NOT NULL DEFAULT 0 CHECK (version_no >= 0),
    updated_by text NOT NULL CHECK (length(btrim(updated_by)) > 0),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE TABLE IF NOT EXISTS approval_delegation_grants (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id uuid NOT NULL REFERENCES tenants(id),
    ledger_version bigint NOT NULL CHECK (ledger_version >= 1),
    project_key text NOT NULL CHECK (project_key ~ '^[A-Z0-9][A-Z0-9_-]{0,63}$'),
    session_ids uuid[] NOT NULL CHECK (cardinality(session_ids) BETWEEN 1 AND 100),
    goal_id uuid,
    actions text[] NOT NULL CHECK (cardinality(actions) BETWEEN 1 AND 8 AND NOT ('change_policy' = ANY(actions))),
    service text,
    secret_change_id uuid,
    retry_limit integer NOT NULL DEFAULT 0 CHECK (retry_limit BETWEEN 0 AND 10),
    cost_limit_usd numeric(12, 4) NOT NULL DEFAULT 0 CHECK (cost_limit_usd >= 0 AND cost_limit_usd <= 1000),
    models text[] NOT NULL DEFAULT ARRAY[]::text[],
    expires_at timestamptz NOT NULL,
    max_count integer NOT NULL CHECK (max_count BETWEEN 1 AND 1000),
    used_count integer NOT NULL DEFAULT 0 CHECK (used_count >= 0),
    reserved_count integer NOT NULL DEFAULT 0 CHECK (reserved_count >= 0),
    used_cost_usd numeric(12, 4) NOT NULL DEFAULT 0 CHECK (used_cost_usd >= 0),
    reserved_cost_usd numeric(12, 4) NOT NULL DEFAULT 0 CHECK (reserved_cost_usd >= 0),
    created_by text NOT NULL CHECK (length(btrim(created_by)) > 0),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    revoked_at timestamptz,
    revoked_by text,
    CHECK (used_count + reserved_count <= max_count),
    CHECK (used_cost_usd + reserved_cost_usd <= cost_limit_usd),
    CHECK (expires_at > created_at),
    CHECK ((revoked_at IS NULL) = (revoked_by IS NULL))
);

CREATE INDEX IF NOT EXISTS idx_approval_delegation_grants_active
    ON approval_delegation_grants (tenant_id, project_key, created_at DESC)
    WHERE revoked_at IS NULL;

CREATE TABLE IF NOT EXISTS approval_delegation_reservations (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id uuid NOT NULL REFERENCES tenants(id),
    grant_id uuid NOT NULL REFERENCES approval_delegation_grants(id),
    idempotency_key text NOT NULL CHECK (length(btrim(idempotency_key)) BETWEEN 1 AND 255),
    request_fingerprint text NOT NULL CHECK (length(request_fingerprint) = 64),
    project_key text NOT NULL CHECK (project_key ~ '^[A-Z0-9][A-Z0-9_-]{0,63}$'),
    session_id uuid NOT NULL,
    goal_id uuid,
    action text NOT NULL CHECK (action <> 'change_policy'),
    service text,
    secret_change_id uuid,
    retry_count integer NOT NULL DEFAULT 0 CHECK (retry_count >= 0),
    reserved_cost_usd numeric(12, 4) NOT NULL DEFAULT 0 CHECK (reserved_cost_usd >= 0),
    consumed_cost_usd numeric(12, 4) CHECK (consumed_cost_usd IS NULL OR consumed_cost_usd >= 0),
    model text,
    executor text NOT NULL CHECK (length(btrim(executor)) > 0),
    status text NOT NULL CHECK (status IN ('reserved', 'consumed', 'released')),
    reserved_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    consumed_at timestamptz,
    released_at timestamptz,
    release_reason text,
    UNIQUE (tenant_id, idempotency_key)
);

CREATE INDEX IF NOT EXISTS idx_approval_delegation_reservations_grant_status
    ON approval_delegation_reservations (tenant_id, grant_id, status);

-- 해제된 예약만 참조를 반환한다. 소비 기록은 위임 만료·철회 후에도 유지한다.
CREATE UNIQUE INDEX IF NOT EXISTS uq_approval_delegation_single_reference
    ON approval_delegation_reservations (tenant_id, secret_change_id)
    WHERE secret_change_id IS NOT NULL AND status IN ('reserved', 'consumed');

CREATE TABLE IF NOT EXISTS approval_delegation_audit_logs (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id uuid NOT NULL REFERENCES tenants(id),
    ledger_version bigint,
    grant_id uuid,
    reservation_id uuid,
    event_kind text NOT NULL CHECK (length(btrim(event_kind)) > 0),
    outcome text NOT NULL CHECK (length(btrim(outcome)) > 0),
    actor text NOT NULL CHECK (length(btrim(actor)) > 0),
    reason_code text,
    details jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE INDEX IF NOT EXISTS idx_approval_delegation_audit_tenant_created
    ON approval_delegation_audit_logs (tenant_id, created_at DESC);
