-- 목적: CEO 승인 1회 재시도 상한 예외를 원자적으로 소비한다.
-- 생성 객체: 표 1(goal_retry_cap_exceptions), 색인 2(uq_goal_retry_cap_exception_unused,
-- uq_goal_retry_cap_exception_job), 함수 1(charge_goal_retry_execution_with_exception).
-- 기존 객체를 변경하지 않음: 기존 실행 장부/상한/계보 함수는 보존한다.
-- 멱등: IF NOT EXISTS 및 표시가 있는 동일 함수의 재적용만 허용한다.
-- BEGIN·COMMIT 없음: 적용기의 트랜잭션을 사용한다.
-- 예외 부여 주체: CEO 승인 후 운영 세션에서 scripts/grant_retry_cap_exception.py --apply 실행.
-- 백업: autoverify backup 을 적용 전에 확인한다.
-- 롤백 주체: CEO 승인 후 운영 세션. 순서: 러너 revert →
-- bash scripts/apply_migration.sh migrations/rollback/20261130_goal_retry_cap_exceptions.down.sql
-- 영향: 예외 승인·소비 이력과 신규 함수가 삭제되며 기존 장부/상한 판정은 보존된다. 먼저 백업한다.
-- 시크릿 주의: 인증 토큰·접속 비밀을 SQL, 승인 참조, 채팅 및 로그에 남기지 않는다.
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

DO $guard$
DECLARE
    v_oid oid := to_regprocedure('charge_goal_retry_execution_with_exception(text,integer)');
BEGIN
    IF v_oid IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM pg_proc WHERE oid = v_oid
          AND position('AADS-RETRY-CAP-CEO-ONE-SHOT' in prosrc) > 0
    ) THEN
        RAISE EXCEPTION 'unmarked retry cap function already exists';
    END IF;
END
$guard$;

CREATE TABLE IF NOT EXISTS goal_retry_cap_exceptions (
    id bigserial PRIMARY KEY,
    tenant_id uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    milestone_id uuid NOT NULL REFERENCES milestones(id) ON DELETE CASCADE,
    lineage text NOT NULL CHECK (btrim(lineage) <> ''),
    approved_by text NOT NULL CHECK (btrim(approved_by) <> ''),
    approval_ref text NOT NULL CHECK (btrim(approval_ref) <> ''),
    reason text NOT NULL CHECK (btrim(reason) <> ''),
    created_at timestamptz NOT NULL DEFAULT now(),
    consumed_by_job_id text,
    consumed_at timestamptz,
    CHECK ((consumed_by_job_id IS NULL) = (consumed_at IS NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_goal_retry_cap_exception_unused
    ON goal_retry_cap_exceptions(tenant_id, milestone_id, lineage)
    WHERE consumed_by_job_id IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_goal_retry_cap_exception_job
    ON goal_retry_cap_exceptions(tenant_id, consumed_by_job_id)
    WHERE consumed_by_job_id IS NOT NULL;

-- 기존 함수가 반환한 검증된 scope/계보만 사용한다. 지시서 예외 문구는 읽지 않는다.
CREATE OR REPLACE FUNCTION charge_goal_retry_execution_with_exception(p_job_id text, p_cap integer DEFAULT 2)
RETURNS jsonb AS $fn$
-- AADS-RETRY-CAP-CEO-ONE-SHOT
DECLARE
    v_result jsonb;
    v_tenant uuid;
    v_ms uuid;
    v_root text;
    v_exception goal_retry_cap_exceptions%ROWTYPE;
BEGIN
    -- 기존 함수와 동일한 job 락: 같은 job 재호출은 멱등이다.
    SELECT tenant_id INTO v_tenant FROM pipeline_jobs WHERE job_id = p_job_id;
    PERFORM pg_advisory_xact_lock(hashtextextended('goal_retry_exec:' || v_tenant::text || ':' || p_job_id, 0));
    v_result := charge_goal_retry_execution(p_job_id, p_cap);
    IF v_result->>'outcome' <> 'cap_exceeded' THEN
        RETURN v_result;
    END IF;
    v_ms := (v_result->>'milestone_id')::uuid;
    v_root := v_result->>'lineage';
    IF EXISTS (SELECT 1 FROM goal_retry_cap_exceptions
               WHERE tenant_id = v_tenant AND milestone_id = v_ms AND lineage = v_root
                 AND consumed_by_job_id = p_job_id) THEN
        RETURN v_result || jsonb_build_object('outcome', 'already_charged');
    END IF;
    SELECT * INTO v_exception FROM goal_retry_cap_exceptions
     WHERE tenant_id = v_tenant AND milestone_id = v_ms AND lineage = v_root
       AND consumed_by_job_id IS NULL
     ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED;
    IF NOT FOUND THEN
        RETURN v_result;
    END IF;
    UPDATE goal_retry_cap_exceptions SET consumed_by_job_id = p_job_id, consumed_at = now()
     WHERE id = v_exception.id;
    -- 이벤트 저장 실패도 소비와 함께 롤백하여 fail closed 한다.
    INSERT INTO pipeline_runner_events(job_id, tenant_id, project, event_type, status, phase, metadata)
    SELECT job_id, tenant_id, project, 'retry_cap_exception_consumed', status, phase,
           jsonb_build_object('exception_id', v_exception.id, 'approval_ref', v_exception.approval_ref,
                              'lineage', v_root, 'milestone_id', v_ms)
      FROM pipeline_jobs WHERE job_id = p_job_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'retry cap exception event job missing';
    END IF;
    RETURN v_result || jsonb_build_object('outcome', 'exception_charged',
                                         'exception_id', v_exception.id);
END
$fn$ LANGUAGE plpgsql;
