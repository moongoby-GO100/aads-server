-- 기대: 5개 컬럼, (tenant_id, session_id) 기본 키, 외래 키 2개.
SELECT column_name, data_type, is_nullable, column_default
  FROM information_schema.columns
 WHERE table_schema = current_schema() AND table_name = 'session_work_patrol_settings'
 ORDER BY ordinal_position;

SELECT pg_get_constraintdef(oid) AS definition
  FROM pg_constraint
 WHERE conrelid = 'session_work_patrol_settings'::regclass AND contype IN ('p', 'f')
 ORDER BY contype, conname;
