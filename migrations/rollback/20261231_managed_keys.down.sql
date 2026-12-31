SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

DROP TABLE IF EXISTS managed_key_audit_logs;
DROP TABLE IF EXISTS managed_key_versions;
DROP TABLE IF EXISTS managed_keys;
DROP FUNCTION IF EXISTS managed_key_audit_append_only();
DROP FUNCTION IF EXISTS managed_key_version_guard();
DROP FUNCTION IF EXISTS managed_key_guard();
