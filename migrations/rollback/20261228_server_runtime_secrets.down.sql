-- 실행 전 백업 필수:
--   \copy (SELECT * FROM server_runtime_secrets) TO '/root/aads/backups/server_runtime_secrets_YYYYMMDD.csv' CSV HEADER
--   \copy (SELECT * FROM server_runtime_secret_audit_logs) TO '/root/aads/backups/server_runtime_secret_audit_logs_YYYYMMDD.csv' CSV HEADER
-- 선행 조치: server_runtime_secrets 를 읽거나 쓰는 API/서비스 경로를 먼저 비활성화한 뒤 실행한다.
-- 20261228_server_runtime_secrets.sql 의 역순 롤백.
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

DROP INDEX IF EXISTS idx_server_runtime_secret_audit_logs_name_created;
DROP TABLE IF EXISTS server_runtime_secret_audit_logs;
DROP TABLE IF EXISTS server_runtime_secrets;
