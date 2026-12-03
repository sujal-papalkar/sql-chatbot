CREATE TABLE IF NOT EXISTS chatbot.verified_sql_regressions (
    example_id uuid PRIMARY KEY REFERENCES chatbot.catalog_examples (id) ON DELETE CASCADE,
    catalog_version text NOT NULL,
    question text NOT NULL,
    candidate_sql text NOT NULL,
    reference_sql text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_catalog_feedback_version_hash
    ON chatbot.catalog_examples (text_hash)
    WHERE source LIKE 'feedback_verified:%';
