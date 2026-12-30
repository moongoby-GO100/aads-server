-- One reservation per execution. Only the async completion transaction can
-- attach its newly inserted review. Legacy reviews require no backfill.
CREATE TABLE IF NOT EXISTS runner_review_evidence (
    request_id uuid PRIMARY KEY,
    job_id text NOT NULL,
    tenant_id uuid NOT NULL,
    session_id text NOT NULL,
    project text NOT NULL,
    runner_host text NOT NULL,
    runner_pid bigint NOT NULL CHECK (runner_pid > 0),
    started_at timestamptz NOT NULL,
    base_sha text NOT NULL CHECK (base_sha ~ '^[0-9a-f]{40}$'),
    commit_sha text NOT NULL CHECK (commit_sha ~ '^[0-9a-f]{40}$' AND commit_sha <> base_sha),
    full_diff_sha256 text NOT NULL CHECK (full_diff_sha256 ~ '^[0-9a-f]{64}$'),
    diff_sha256 text NOT NULL CHECK (diff_sha256 ~ '^[0-9a-f]{64}$'),
    input_sha256 text NOT NULL CHECK (input_sha256 ~ '^[0-9a-f]{64}$'),
    instruction_sha256 text NOT NULL CHECK (instruction_sha256 ~ '^[0-9a-f]{64}$'),
    wire_sha256 text NOT NULL CHECK (wire_sha256 ~ '^[0-9a-f]{64}$'),
    files_changed jsonb NOT NULL CHECK (jsonb_typeof(files_changed) = 'array'),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    review_id uuid UNIQUE REFERENCES code_reviews(id),
    payload_sha256 text,
    completed_at timestamptz,
    consumed_at timestamptz,
    UNIQUE (job_id, started_at),
    CHECK ((review_id IS NULL) = (completed_at IS NULL)),
    CHECK ((review_id IS NULL) = (payload_sha256 IS NULL)),
    CHECK (consumed_at IS NULL OR review_id IS NOT NULL)
);
