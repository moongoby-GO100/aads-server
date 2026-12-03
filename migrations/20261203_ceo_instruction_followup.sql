-- 미응답 지시 재처리: 기존 상태 CHECK 는 보존하고 FAILED 는 followup_status 로 투영한다.
ALTER TABLE chat_interrupt_states ADD COLUMN IF NOT EXISTS followup_status TEXT;
ALTER TABLE chat_interrupt_states ADD COLUMN IF NOT EXISTS followup_attempts INTEGER NOT NULL DEFAULT 0;
ALTER TABLE chat_interrupt_states ADD COLUMN IF NOT EXISTS followup_scheduled_at TIMESTAMPTZ;
ALTER TABLE chat_interrupt_states ADD COLUMN IF NOT EXISTS followup_queue_id UUID;
ALTER TABLE chat_interrupt_states ADD COLUMN IF NOT EXISTS followup_execution_id UUID;
CREATE INDEX IF NOT EXISTS idx_chat_interrupt_followup_pending
    ON chat_interrupt_states (followup_status, followup_scheduled_at)
    WHERE followup_status IN ('SCHEDULED', 'BOUND');
-- Actual feature introduction, retained on repeat migration. No pre-rollout ended turn is eligible.
INSERT INTO feature_flags (flag_key, enabled, last_changed_by, last_changed_at, notes)
VALUES ('ceo_instruction_followup', TRUE, 'migration:20261203', NOW(), '미응답 지시 재처리 도입 시각')
ON CONFLICT (flag_key) DO NOTHING;
