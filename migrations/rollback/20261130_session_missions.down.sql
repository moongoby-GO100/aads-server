-- 비파괴 롤백: MISSION_CHARTER=0, MEMORY_RESPONSIBILITY_LEDGER=0 후 이전 코드로 복귀.
-- session_missions 및 저장된 버전은 감사·재활성화를 위해 그대로 보존한다.
BEGIN;
UPDATE feature_flags SET enabled=false
WHERE flag_key IN ('mission_charter', 'memory_responsibility_ledger');
COMMIT;
