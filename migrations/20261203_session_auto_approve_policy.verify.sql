-- 읽기 전용 SELECT 만. 적용 후 객체·컬럼·색인·FK 를 확인한다. 각 쿼리는 기대 결과를 주석으로 적었다.
-- 주의: apply_migration.sh 는 이 파일을 COMMIT 전 같은 트랜잭션에서 실행한다. SELECT 는 실패해도 롤백을 일으키지 않으므로
-- 이 파일은 사람이 결과를 읽어 판정하는 확인용이다(자동 차단이 필요하면 별도 DO 블록 검증이 필요하다).

-- 1) 기대: 1행, table_exists = true
SELECT to_regclass('session_auto_approve_policies') IS NOT NULL AS table_exists;

-- 2) 기대: 12행(id, tenant_id, session_id, enabled, expires_at, max_count, used_count, excluded_categories,
--    created_by, created_at, disabled_at, disabled_reason).
--    is_nullable = YES 는 disabled_at, disabled_reason 둘뿐이고 나머지 10개는 NO.
--    타입: uuid×3, boolean, timestamptz×3(expires_at/created_at/disabled_at), integer×2, ARRAY, text×2.
SELECT column_name, data_type, is_nullable, column_default
  FROM information_schema.columns
 WHERE table_schema = current_schema() AND table_name = 'session_auto_approve_policies'
 ORDER BY ordinal_position;

-- 3) 기대: 제약 종류별 — p(PK) 1, u(UNIQUE tenant_id,session_id) 1, f(FK) 2, c(CHECK) 2 이상
--    (max_count IN (20,50,100) 과 used_count 범위). NOT NULL 은 PG 버전에 따라 n 으로 추가 표시될 수 있다.
SELECT conname, contype, pg_get_constraintdef(oid) AS definition
  FROM pg_constraint
 WHERE conrelid = to_regclass('session_auto_approve_policies')
 ORDER BY contype, conname;

-- 4) 기대: 2행.
--    tenant_id  -> tenants(id)       on_delete = 'a'(NO ACTION)
--    session_id -> chat_sessions(id) on_delete = 'c'(CASCADE)
SELECT a.attname AS column_name,
       c.confrelid::regclass AS references_table,
       c.confdeltype AS on_delete
  FROM pg_constraint c
  JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY (c.conkey)
 WHERE c.conrelid = to_regclass('session_auto_approve_policies') AND c.contype = 'f'
 ORDER BY a.attname;

-- 5) 기대: 1행. UNIQUE (tenant_id, session_id) 로 만들어진 색인이며 indisunique = true
SELECT i.indexrelid::regclass AS index_name, i.indisunique, pg_get_indexdef(i.indexrelid) AS definition
  FROM pg_index i
  JOIN pg_constraint c ON c.conindid = i.indexrelid
 WHERE c.conrelid = to_regclass('session_auto_approve_policies') AND c.contype = 'u';

-- 6) 기대: 1행. indexdef 에 ON agent_permission_requests, (tenant_id, requested_by, decided_at DESC),
--    WHERE ((decided_by)::text ~~ 'policy:%'::text) 가 모두 들어 있다.
SELECT indexname, indexdef
  FROM pg_indexes
 WHERE schemaname = current_schema()
   AND tablename = 'agent_permission_requests'
   AND indexname = 'idx_permission_policy_history';

-- 7) 기대: 1행, index_is_valid = true, index_is_partial = true (부분 색인, 유효)
SELECT i.indisvalid AS index_is_valid, i.indpred IS NOT NULL AS index_is_partial
  FROM pg_index i
 WHERE i.indexrelid = to_regclass('idx_permission_policy_history');

-- 8) 기대: 1행. enabled 기본값 false, used_count 기본값 0, excluded_categories 기본값에
--    production_deploy, db_write, live_trading, cost_over_5, external_send 5개가 모두 들어 있다.
SELECT (SELECT column_default FROM information_schema.columns
         WHERE table_schema = current_schema() AND table_name = 'session_auto_approve_policies' AND column_name = 'enabled') AS enabled_default,
       (SELECT column_default FROM information_schema.columns
         WHERE table_schema = current_schema() AND table_name = 'session_auto_approve_policies' AND column_name = 'used_count') AS used_count_default,
       (SELECT column_default FROM information_schema.columns
         WHERE table_schema = current_schema() AND table_name = 'session_auto_approve_policies' AND column_name = 'excluded_categories') AS excluded_default;
