-- 오비서 확장 알림 플랫폼. 적용 DB: obys (업무 DB). 멱등.
BEGIN;
CREATE TABLE IF NOT EXISTS obys_push_subscriptions (
 id BIGSERIAL PRIMARY KEY, tenant_id UUID NOT NULL, business_id TEXT NOT NULL,
 user_email TEXT NOT NULL, endpoint TEXT NOT NULL, subscription JSONB NOT NULL,
 device TEXT NOT NULL DEFAULT '', enabled BOOLEAN NOT NULL DEFAULT TRUE,
 created_at TIMESTAMPTZ NOT NULL DEFAULT now(), last_success_at TIMESTAMPTZ,
 last_failure_at TIMESTAMPTZ, failure_count INTEGER NOT NULL DEFAULT 0,
 UNIQUE(tenant_id,business_id,user_email,endpoint),
 FOREIGN KEY(business_id) REFERENCES yeoljeong_business_tenant_mapping(business_id)
);
CREATE TABLE IF NOT EXISTS obys_notification_preferences (
 tenant_id UUID NOT NULL, business_id TEXT NOT NULL, user_email TEXT NOT NULL,
 type_key TEXT NOT NULL, enabled BOOLEAN NOT NULL,
 PRIMARY KEY(tenant_id,business_id,user_email,type_key)
);
-- user_email='' 는 사업자 정책, 그 밖에는 본인 설정이다.
CREATE TABLE IF NOT EXISTS obys_notification_deliveries (
 id BIGSERIAL PRIMARY KEY, tenant_id UUID NOT NULL, business_id TEXT NOT NULL,
 user_email TEXT NOT NULL, type_key TEXT NOT NULL, work_date DATE NOT NULL,
 result TEXT NOT NULL DEFAULT 'claimed', created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
 completed_at TIMESTAMPTZ,
 UNIQUE(tenant_id,business_id,user_email,type_key,work_date)
);
CREATE INDEX IF NOT EXISTS obys_push_active ON obys_push_subscriptions(tenant_id,business_id,user_email) WHERE enabled;
DO $grant$ BEGIN
 IF EXISTS(SELECT 1 FROM pg_roles WHERE rolname='acct_business_runtime_r5') THEN
 GRANT SELECT,INSERT,UPDATE ON obys_push_subscriptions,obys_notification_preferences,obys_notification_deliveries TO acct_business_runtime_r5;
 GRANT USAGE,SELECT ON SEQUENCE obys_push_subscriptions_id_seq,obys_notification_deliveries_id_seq TO acct_business_runtime_r5;
 END IF;
END $grant$;
COMMIT;
