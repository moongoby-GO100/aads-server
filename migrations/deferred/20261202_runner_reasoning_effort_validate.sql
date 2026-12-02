-- 자동 적용 대상 아님(migrations/deferred 는 scripts/apply_release_migrations.sh 가 보지 않는다).
-- 사람이 `psql -v ON_ERROR_STOP=1 -f <파일>` 로 직접 실행한다. BEGIN/COMMIT 이 파일 안에 있다.
-- 목적: 20261201 이 NOT VALID 로 붙인 제약을 검증한다. lock_timeout 5초, statement_timeout 300초.
BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '300s';
ALTER TABLE pipeline_jobs VALIDATE CONSTRAINT pipeline_jobs_reasoning_effort_source_check;
COMMIT;
