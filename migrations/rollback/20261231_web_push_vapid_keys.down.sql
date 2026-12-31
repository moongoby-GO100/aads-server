-- 앱을 먼저 두 서버 모두 이전 이미지로 되돌린 뒤 실행
-- 웹 푸시 서명키는 서버 전체가 공유하므로 키와 상태 표에 tenant_id를 두지 않는다.
BEGIN;
DROP TABLE IF EXISTS web_push_key_audit_logs;
DROP TABLE IF EXISTS web_push_vapid_keys;
DROP TABLE IF EXISTS web_push_key_state;
DROP FUNCTION IF EXISTS web_push_key_guard();
COMMIT;
