-- 추가형 전용. 정책은 승인 카드/기존 실행 grant 목록과 분리한다.
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';
CREATE TABLE IF NOT EXISTS session_auto_approve_policies (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id uuid NOT NULL REFERENCES tenants(id),
    session_id uuid NOT NULL REFERENCES chat_sessions(id) ON DELETE CASCADE,
    enabled boolean NOT NULL DEFAULT false,
    expires_at timestamptz NOT NULL,
    max_count integer NOT NULL CHECK (max_count IN (20, 50, 100)),
    used_count integer NOT NULL DEFAULT 0 CHECK (used_count >= 0 AND used_count <= max_count),
    excluded_categories text[] NOT NULL DEFAULT ARRAY[
        'production_deploy','db_write','live_trading','cost_over_5','external_send'],
    created_by text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    disabled_at timestamptz,
    disabled_reason text,
    UNIQUE (tenant_id, session_id)
);
CREATE INDEX IF NOT EXISTS idx_permission_policy_history
    ON agent_permission_requests (tenant_id, requested_by, decided_at DESC)
    WHERE decided_by LIKE 'policy:%';
