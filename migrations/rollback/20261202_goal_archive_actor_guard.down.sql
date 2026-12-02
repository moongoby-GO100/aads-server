BEGIN;
DROP TRIGGER IF EXISTS trg_goal_active_archive_guard ON goals;
DROP FUNCTION IF EXISTS goal_active_archive_guard();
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
        NULL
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
           note      = COALESCE(NEW.note, a.note),
           tenant_id = COALESCE(a.tenant_id, NEW.tenant_id)
     WHERE a.id = existing_id;

    RETURN NULL;
EXCEPTION WHEN others THEN
    RAISE WARNING 'goal_status_audit_merge failed goal_id=%: %', NEW.goal_id, SQLERRM;
    RETURN NEW;
END;
$$;

COMMIT;
