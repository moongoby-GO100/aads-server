-- CEO 승인 1회 예외. 기존 실행 장부/상한/계보 함수는 변경하지 않는다.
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
