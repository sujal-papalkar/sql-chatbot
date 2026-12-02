ALTER TABLE chatbot.feedback
    ADD COLUMN IF NOT EXISTS review_status text NOT NULL DEFAULT 'pending',
    ADD COLUMN IF NOT EXISTS reviewed_by text,
    ADD COLUMN IF NOT EXISTS reviewed_at timestamptz,
    ADD COLUMN IF NOT EXISTS corrected_sql text,
    ADD COLUMN IF NOT EXISTS promoted_example_id uuid;

CREATE INDEX IF NOT EXISTS idx_feedback_review_status
    ON chatbot.feedback (review_status, created_at DESC);
