-- 업무 DB obys 전용. 월 확정 이력 및 실제 수정 반영값 보존.
BEGIN;
SET LOCAL lock_timeout = '5s';
DO $$ BEGIN
    IF current_database() <> 'obys' THEN
        RAISE EXCEPTION 'OBYS business database required';
    END IF;
END $$;
CREATE TABLE IF NOT EXISTS public.obys_attendance_month_closes (
    id TEXT PRIMARY KEY,
    tenant_id UUID NOT NULL,
    business_id TEXT NOT NULL REFERENCES public.yeoljeong_businesses(id),
    month TEXT NOT NULL CHECK (month ~ '^[0-9]{4}-(0[1-9]|1[0-2])$'),
    status TEXT NOT NULL CHECK (status IN ('confirmed','reopened')),
    confirmed_by TEXT NOT NULL,
    confirmed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    reopened_by TEXT, reopened_at TIMESTAMPTZ, reopen_reason TEXT,
    snapshot JSONB NOT NULL DEFAULT '{}', version INTEGER NOT NULL DEFAULT 1
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_obys_month_close_confirmed
    ON public.obys_attendance_month_closes(business_id,month) WHERE status='confirmed';
ALTER TABLE public.obys_attendance_corrections ADD COLUMN IF NOT EXISTS applied JSONB NULL;
DO $$ BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='acct_business_runtime_r5') THEN
        GRANT SELECT,INSERT,UPDATE ON public.obys_attendance_month_closes TO acct_business_runtime_r5;
    END IF;
END $$;
COMMIT;
