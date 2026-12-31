-- 20261230_runner_review_evidence.sql 되돌리기. 대표님 승인 후 AADS CTO 세션이 scripts/run_migration_down.sh 로만 실행한다.
-- 선행 조치: 이 표에 쓰는 러너 스크립트와 API 판을 먼저 이전 판으로 되돌린다.
-- 거부 조건: 적용 전에 표가 없었다는 기록(schema_migrations.note 의 precheck=absent)이 없거나, 표에 행이 1건이라도 있으면 전체를 취소한다.
-- 기존 표는 바꾸지 않는다. CASCADE 를 쓰지 않으므로 다른 객체가 이 표를 참조하면 실패하고 전체가 취소된다.
-- 적용 기록도 함께 지운다. 기록이 남으면 다음 배포가 이 SQL 을 건너뛴다.
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

DO $guard$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM public.schema_migrations
         WHERE filename = 'migrations/20261230_runner_review_evidence.sql'
           AND note::jsonb ->> 'precheck' = 'absent'
    ) THEN
        RAISE EXCEPTION 'rollback refused: no precheck=absent record for 20261230_runner_review_evidence';
    END IF;
END $guard$;

LOCK TABLE public.runner_review_evidence IN ACCESS EXCLUSIVE MODE;

DO $rows$
BEGIN
    IF EXISTS (SELECT 1 FROM public.runner_review_evidence) THEN
        RAISE EXCEPTION 'rollback refused: rows exist';
    END IF;
END $rows$;

DROP TABLE public.runner_review_evidence;

DELETE FROM public.schema_migrations WHERE filename = 'migrations/20261230_runner_review_evidence.sql';
COMMIT;
