-- 읽기 전용 SELECT 만. 롤백은 migrations/rollback/20261203_ceo_instruction_followup.down.sql 에 이미 있다.
-- 주의: apply_migration.sh 는 이 파일을 COMMIT 전 같은 트랜잭션에서 실행한다. SELECT 는 실패해도 롤백을 일으키지 않으므로
-- 이 파일은 사람이 결과를 읽어 판정하는 확인용이다.

-- 1) 기대: 5행. followup_attempts 만 integer / is_nullable = NO / 기본값 0, 나머지는 YES.
--    followup_status text, followup_scheduled_at timestamp with time zone,
--    followup_queue_id uuid, followup_execution_id uuid
SELECT column_name, data_type, is_nullable, column_default
  FROM information_schema.columns
 WHERE table_schema = current_schema()
   AND table_name = 'chat_interrupt_states'
   AND column_name IN ('followup_status', 'followup_attempts', 'followup_scheduled_at',
                       'followup_queue_id', 'followup_execution_id')
 ORDER BY column_name;

-- 2) 기대: 1행. indexdef 에 (followup_status, followup_scheduled_at) 과
--    WHERE (followup_status = ANY (ARRAY['SCHEDULED'::text, 'BOUND'::text])) 가 들어 있다.
SELECT indexname, indexdef
  FROM pg_indexes
 WHERE schemaname = current_schema()
   AND tablename = 'chat_interrupt_states'
   AND indexname = 'idx_chat_interrupt_followup_pending';

-- 3) 기대: 1행, index_is_valid = true, index_is_partial = true
SELECT i.indisvalid AS index_is_valid, i.indpred IS NOT NULL AS index_is_partial
  FROM pg_index i
 WHERE i.indexrelid = to_regclass('idx_chat_interrupt_followup_pending');

-- 4) 기대: 1행, flag_key = 'ceo_instruction_followup'.
--    enabled = true (최초 적용 직후. 롤백 후에는 false), last_changed_by = 'migration:20261203' (재적용·수동 변경 시 다를 수 있음),
--    notes = '미응답 지시 재처리 도입 시각'
SELECT flag_key, enabled, last_changed_by, last_changed_at, notes
  FROM feature_flags
 WHERE flag_key = 'ceo_instruction_followup';
