BEGIN;
CREATE OR REPLACE FUNCTION goal_status_audit_capture() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO goal_status_audit
        (goal_id, old_status, new_status, changed_at, actor, source, tenant_id, note)
    VALUES (
        NEW.id,
        OLD.status,
        NEW.status,
        now(),
        NULLIF(current_setting('aads.audit_actor', true), ''),
        COALESCE(NULLIF(current_setting('aads.audit_source', true), ''), 'db_trigger'),
        NEW.tenant_id,
        NULLIF(concat_ws('; ',
            CASE WHEN NULLIF(current_setting('aads.audit_actor', true), '') IS NULL
                       OR NULLIF(current_setting('aads.audit_source', true), '') IS NULL
                 THEN format('unattributed app=%s user=%s',
                     current_setting('application_name', true), session_user) END,
            CASE WHEN NEW.status = 'archived' AND OLD.status IS DISTINCT FROM 'archived'
                      AND current_setting('aads.allow_active_goal_archive', true) = '1'
                 THEN 'override' END), '')
    );
    RETURN NULL;
EXCEPTION WHEN others THEN
    RAISE WARNING 'goal_status_audit_capture failed goal_id=% %->%: %',
        NEW.id, OLD.status, NEW.status, SQLERRM;
    RETURN NULL;
END;
$$;

CREATE OR REPLACE FUNCTION goal_status_audit_merge() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    existing_id BIGINT;
BEGIN
    -- 트리거가 넣는 행은 그대로 넣는다. 병합 대상은 애플리케이션이 직접 넣는 행뿐이다.
    IF pg_trigger_depth() > 1 THEN
        RETURN NEW;
    END IF;

    SELECT a.id INTO existing_id
      FROM goal_status_audit a
     WHERE a.goal_id = NEW.goal_id
       AND a.old_status IS NOT DISTINCT FROM NEW.old_status
       AND a.new_status IS NOT DISTINCT FROM NEW.new_status
       AND a.changed_at > now() - interval '5 seconds'
     ORDER BY a.changed_at DESC, a.id DESC
     LIMIT 1
     FOR UPDATE;

    IF existing_id IS NULL THEN
        RETURN NEW;
    END IF;

    UPDATE goal_status_audit a
       SET actor     = COALESCE(NEW.actor, a.actor),
           source    = CASE WHEN a.source IS NULL OR a.source = 'db_trigger'
                            THEN COALESCE(NEW.source, a.source)
                            ELSE a.source END,
           note      = NULLIF(concat_ws('; ', NULLIF(a.note, ''), NULLIF(NEW.note, '')), ''),
           tenant_id = COALESCE(a.tenant_id, NEW.tenant_id)
     WHERE a.id = existing_id;

    RETURN NULL;
EXCEPTION WHEN others THEN
    RAISE WARNING 'goal_status_audit_merge failed goal_id=%: %', NEW.goal_id, SQLERRM;
    RETURN NEW;
END;
$$;

-- Recent activity cannot be archived without an explicit transaction-local override.
CREATE OR REPLACE FUNCTION goal_active_archive_guard() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    activity text;
    cutoff timestamptz := now() - interval '7 days';
BEGIN
    IF NEW.status IS DISTINCT FROM 'archived' OR OLD.status IS NOT DISTINCT FROM 'archived'
       OR current_setting('aads.allow_active_goal_archive', true) = '1' THEN
        RETURN NEW;
    END IF;
    IF EXISTS (
        SELECT 1 FROM mockup_review_heads h
        JOIN mockup_review_revisions r ON r.head_id = h.id
        WHERE h.goal_id = NEW.id AND h.tenant_id = NEW.tenant_id AND r.created_at >= cutoff
    ) THEN
        activity := 'mockup_review_revisions';
    ELSIF EXISTS (
        SELECT 1 FROM goal_task_links l
        LEFT JOIN milestones m ON m.id = l.milestone_id
        JOIN pipeline_jobs j ON j.job_id = l.task_id
        WHERE l.task_type = 'pipeline_job' AND l.tenant_id = NEW.tenant_id
          AND (l.goal_id = NEW.id OR m.goal_id = NEW.id)
          AND (j.created_at >= cutoff OR j.updated_at >= cutoff)
    ) THEN
        activity := 'pipeline_jobs';
    ELSIF EXISTS (
        SELECT 1 FROM project_document_revisions r
        WHERE r.goal_id = NEW.id AND r.tenant_id = NEW.tenant_id AND r.created_at >= cutoff
    ) THEN
        activity := 'project_document_revisions';
    END IF;
    IF activity IS NOT NULL THEN
        RAISE EXCEPTION USING ERRCODE = 'GA001',
            MESSAGE = format('active goal archive refused goal_id=%s activity=%s', NEW.id, activity);
    END IF;
    RETURN NEW;
END;
$$;

CREATE OR REPLACE TRIGGER trg_goal_active_archive_guard
    BEFORE UPDATE OF status ON goals
    FOR EACH ROW EXECUTE FUNCTION goal_active_archive_guard();
COMMIT;
