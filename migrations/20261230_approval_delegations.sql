-- 추가형 전용: 민감 권한 한정 사전 위임의 원장, 위임 내용, 예약·소비 장부, 감사 기록 표 4개와 색인 4개를 만든다. 기존 표의 행과 열은 바꾸지 않는다.
-- 적용 주체: deploy.sh 가 부르는 scripts/apply_release_migrations.sh 와 scripts/apply_migration.sh. 배포 승인은 별도로 받는다.
-- 트랜잭션: 적용기가 파일마다 BEGIN … COMMIT 으로 감싸고 schema_migrations 기록도 같은 트랜잭션에 남긴다. 이 파일에는 BEGIN/COMMIT 이 없다.
-- 적용 전 확인: 적용기가 같은 이름의 표·색인이 이미 있는지 조회하고, 하나라도 있으면 적용하지 않는다.
-- 실패 시: 문장이 하나라도 실패하면 이 파일 전체와 적용 기록이 취소된다. 앞서 COMMIT 된 다른 파일은 남는다.
--   배포는 API 전환 전에 멈춘다. 같은 자리에서 재시도하지 않고, 남은 상태를 AADS CTO 세션이 조회해 대표님께 보고한다.
-- 잠금: 외래키를 만드는 동안 tenants 쓰기가 기다릴 수 있다. 잠금 대기는 5초, 문장 실행은 60초로 제한한다.
-- 쓰는 주체: API 의 app/services/approval_delegation.py.
-- 저장 데이터: 테넌트·세션·목표·변경 건의 식별자, 위임을 만들거나 취소한 사용자의 식별자, 한도와 상태.
--   비밀번호·토큰·키 값과 이메일·이름·전화번호를 담는 전용 열은 없다. secret_change_id 는 비밀값이 아니라 변경 건 번호다.
--   details(jsonb)와 idempotency_key(text)는 형식을 DB 가 제한하지 않는다. 자동 삭제와 보존 기한은 없다.
-- 되돌리기: migrations/rollback/20261230_approval_delegations.down.sql. 행이 1건이라도 있으면 거부한다.
--   API 만 이전 판으로 되돌리면 표는 남는다. 행이 있으면 해당 tenants 행의 삭제를 외래키가 막는다.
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
