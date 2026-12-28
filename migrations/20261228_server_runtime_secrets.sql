-- 추가형 전용. 서버 런타임 비밀값(허용 목록) 암호화 저장소 및 감사 로그 테이블.
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

CREATE TABLE IF NOT EXISTS server_runtime_secrets (
    name TEXT PRIMARY KEY,
    encrypted_value TEXT NOT NULL,
    created_by TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS server_runtime_secret_audit_logs (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    secret_name TEXT NOT NULL,
    action TEXT NOT NULL,
    outcome TEXT NOT NULL,
    actor_user_id TEXT,
    actor_email TEXT,
    actor_auth_type TEXT,
    reason TEXT,
    client_ip TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_server_runtime_secret_audit_logs_name_created
    ON server_runtime_secret_audit_logs (secret_name, created_at DESC);
