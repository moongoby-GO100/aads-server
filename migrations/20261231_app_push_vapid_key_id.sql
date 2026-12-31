ALTER TABLE app_push_subscriptions
    ADD COLUMN IF NOT EXISTS vapid_key_id TEXT NULL
    CONSTRAINT app_push_subscriptions_vapid_key_id_check
    CHECK (vapid_key_id IS NULL OR vapid_key_id ~ '^[0-9a-f]{16}$');
