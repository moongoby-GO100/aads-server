-- Nullable compatibility payload; existing rows remain unchanged.
-- Stores the redacted, bounded result_evidence.body, never raw worker output.
-- Canonical result_evidence (including body) is already in payload_sha256;
-- this derived compatibility column is not hashed a second time.
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '30s';
ALTER TABLE code_review_requests ADD COLUMN IF NOT EXISTS result_output TEXT;
