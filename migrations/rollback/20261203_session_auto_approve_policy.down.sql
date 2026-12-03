-- 실행 전 정책 행 백업: \copy (SELECT * FROM session_auto_approve_policies) TO '/root/aads/backups/session_auto_approve_policies_YYYYMMDD.csv' CSV HEADER 선행 필수. 코드 쪽 선행 조치: 정책 기능 플래그/호출 경로를 먼저 끈다(정책 표를 읽는 코드가 남아 있으면 DROP 직후 오류).
-- 20261203_session_auto_approve_policy.sql 의 역순 롤백. 본 SQL 이 만든 객체 둘뿐이다:
--   1) agent_permission_requests 부분 색인 idx_permission_policy_history (기존 표는 건드리지 않는다)
--   2) 정책 표 session_auto_approve_policies (UNIQUE/CHECK/PK 제약은 표와 함께 사라진다)
-- 정책으로 자동 승인된 기존 agent_permission_requests 행(decided_by LIKE 'policy:%')은 감사 이력이므로 삭제하지 않는다.
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';
DROP INDEX IF EXISTS idx_permission_policy_history;
DROP TABLE IF EXISTS session_auto_approve_policies;
