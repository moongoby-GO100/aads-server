-- pipeline_job_checkpoints 롤백 (migrations/20261104_pipeline_job_checkpoints.sql 의 "롤백 SQL" 절과 동일).
-- 경고: 앱(러너)이 체크포인트를 쓰지 않는 상태에서만 실행한다. 저장된 체크포인트가 모두 사라진다.
-- 자동 적용 대상이 아니다(migrations/rollback/ 는 수동 실행용).
DROP FUNCTION IF EXISTS aads_pipeline_job_checkpoints_purge_terminal();
DROP FUNCTION IF EXISTS aads_pipeline_job_checkpoints_prune(interval);
DROP TABLE IF EXISTS pipeline_job_checkpoints;
