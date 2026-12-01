ALTER TABLE pipeline_jobs ADD COLUMN IF NOT EXISTS reasoning_effort_requested VARCHAR;
ALTER TABLE pipeline_jobs ADD COLUMN IF NOT EXISTS reasoning_effort_source VARCHAR DEFAULT 'default' CHECK (reasoning_effort_source IN ('explicit', 'session', 'default'));
ALTER TABLE pipeline_jobs ADD COLUMN IF NOT EXISTS reasoning_effort_applied JSONB;
