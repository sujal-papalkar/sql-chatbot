ALTER TABLE chatbot.validated_sql_templates
    ADD COLUMN IF NOT EXISTS semantic_key text;

CREATE INDEX IF NOT EXISTS idx_validated_sql_templates_semantic_key
    ON chatbot.validated_sql_templates (semantic_key, expires_at DESC)
    WHERE semantic_key IS NOT NULL;
