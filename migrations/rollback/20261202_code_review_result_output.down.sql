-- Manual rollback: back up result_output before removing this compatibility payload.
ALTER TABLE code_review_requests DROP COLUMN IF EXISTS result_output;
