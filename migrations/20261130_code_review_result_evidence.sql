-- Optional bounded, redacted worker self-report; NULL preserves legacy requests.
ALTER TABLE code_review_requests
    ADD COLUMN IF NOT EXISTS result_evidence JSONB;
