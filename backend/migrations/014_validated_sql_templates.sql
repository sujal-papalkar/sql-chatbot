CREATE TABLE IF NOT EXISTS chatbot.validated_sql_templates (
    context_key text PRIMARY KEY,
    queries jsonb NOT NULL,
    expires_at timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_validated_sql_templates_expiry
    ON chatbot.validated_sql_templates (expires_at);

ALTER TABLE chatbot.catalog_columns
    ADD COLUMN IF NOT EXISTS is_nullable boolean;
