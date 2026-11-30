-- 파괴적 롤백(예외 승인·소비 이력 삭제). 되돌림 전 goal_retry_cap_exceptions 를 백업한다.
-- CEO 승인 후 운영 세션: 백업 확인 → 러너 revert → 이 파일 실행.
-- 예외 승인·소비 이력이 삭제된다. 기존 장부/상한 함수는 보존한다.
DROP FUNCTION IF EXISTS charge_goal_retry_execution_with_exception(text, integer);
DROP TABLE IF EXISTS goal_retry_cap_exceptions;
