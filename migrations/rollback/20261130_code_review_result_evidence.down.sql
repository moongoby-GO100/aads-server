-- 자동 실행 대상 아님. CEO 승인 후 운영 절차에서 수동 실행한다.
-- 수동 실행 예: `psql -v ON_ERROR_STOP=1 --single-transaction -f <파일>`
-- 결과 열의 데이터가 삭제되므로 백업과 API/러너 호환성 확인 후 실행한다.
BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '30s';
ALTER TABLE public.code_review_requests DROP COLUMN IF EXISTS result_evidence;
COMMIT;
