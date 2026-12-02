-- Executed inside the migration and ledger transaction (scripts/apply_migration.sh). Read-only.
DO $$
DECLARE
    capture_def text;
    merge_def   text;
BEGIN
    -- 이전부터 있던 함수이므로 존재가 아니라 새 본문의 고유 표지로 적용을 증명한다.
    SELECT pg_get_functiondef(to_regprocedure('goal_status_audit_capture()')) INTO capture_def;
    IF capture_def IS NULL
       OR position('unattributed app=' IN capture_def) = 0
       OR position('aads.allow_active_goal_archive' IN capture_def) = 0 THEN
        RAISE EXCEPTION 'goal archive guard verification failed: goal_status_audit_capture body not updated';
    END IF;

    SELECT pg_get_functiondef(to_regprocedure('goal_status_audit_merge()')) INTO merge_def;
    IF merge_def IS NULL
       OR position('NULLIF(a.note,' IN merge_def) = 0
       OR position('NULLIF(NEW.note,' IN merge_def) = 0 THEN
        RAISE EXCEPTION 'goal archive guard verification failed: goal_status_audit_merge body not updated';
    END IF;

    IF to_regprocedure('goal_active_archive_guard()') IS NULL THEN
        RAISE EXCEPTION 'goal archive guard verification failed: goal_active_archive_guard() missing';
    END IF;

    -- tgtype: ROW=1, BEFORE=2, UPDATE=16 -> 19
    IF NOT EXISTS (
        SELECT 1 FROM pg_trigger
         WHERE tgrelid = to_regclass('goals')
           AND tgname = 'trg_goal_active_archive_guard'
           AND NOT tgisinternal
           AND tgfoid = to_regprocedure('goal_active_archive_guard()')::oid
           AND (tgtype & 2) = 2      -- BEFORE
           AND (tgtype & 16) = 16    -- UPDATE
           AND (tgtype & 1) = 1      -- FOR EACH ROW
    ) THEN
        RAISE EXCEPTION 'goal archive guard verification failed: trigger trg_goal_active_archive_guard on goals';
    END IF;
END;
$$;
