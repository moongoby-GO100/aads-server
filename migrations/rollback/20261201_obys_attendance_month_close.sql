-- 업무 DB 전용. 이력이 있으면 중단한다. 승인된 별도 보존 절차 없이는 제거하지 않는다.
BEGIN;
SET LOCAL lock_timeout = '5s';
DO $$ BEGIN
    IF current_database() <> 'obys' THEN
        RAISE EXCEPTION 'OBYS business database required';
    END IF;
    IF EXISTS (SELECT 1 FROM public.obys_attendance_month_closes)
       OR EXISTS (SELECT 1 FROM public.obys_attendance_corrections WHERE applied IS NOT NULL) THEN
        RAISE EXCEPTION 'month close/applied history exists; rollback refused';
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='acct_business_runtime_r5') THEN
        REVOKE SELECT,INSERT,UPDATE ON public.obys_attendance_month_closes FROM acct_business_runtime_r5;
    END IF;
END $$;
ALTER TABLE public.obys_attendance_corrections DROP COLUMN applied;
DROP TABLE public.obys_attendance_month_closes;
COMMIT;
