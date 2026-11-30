ALTER TABLE chatbot.catalog_columns
    ADD COLUMN IF NOT EXISTS value_indexable BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS reviewed BOOLEAN NOT NULL DEFAULT FALSE;

CREATE TABLE IF NOT EXISTS chatbot.catalog_scopes (
    scope_value TEXT PRIMARY KEY,
    scope_type TEXT NOT NULL,
    source_table TEXT NOT NULL DEFAULT '',
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
