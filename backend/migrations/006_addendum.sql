-- 006_addendum.sql
-- Adds learned terms, catalog vocabulary, display columns/column roles,
-- turn interpretation/rewrites/warnings, and trigram indexes on catalog tables/columns.

CREATE EXTENSION IF NOT EXISTS pg_trgm;

ALTER TABLE chatbot.catalog_tables
    ADD COLUMN IF NOT EXISTS display_columns TEXT[] NOT NULL DEFAULT '{}';

ALTER TABLE chatbot.catalog_columns
    ADD COLUMN IF NOT EXISTS role TEXT NOT NULL DEFAULT 'category';

ALTER TABLE chatbot.turns
    ADD COLUMN IF NOT EXISTS interpretation TEXT NULL,
    ADD COLUMN IF NOT EXISTS rewrites JSONB NOT NULL DEFAULT '[]'::jsonb,
    ADD COLUMN IF NOT EXISTS warnings JSONB NOT NULL DEFAULT '[]'::jsonb;

CREATE TABLE IF NOT EXISTS chatbot.catalog_learned_terms (
    raw_term TEXT PRIMARY KEY,
    resolved_type TEXT NOT NULL,
    resolved_value TEXT NOT NULL,
    target_table TEXT NOT NULL,
    target_column TEXT NOT NULL,
    language TEXT NOT NULL DEFAULT 'unknown',
    confirmations INT NOT NULL DEFAULT 0,
    thumbs_up INT NOT NULL DEFAULT 0,
    thumbs_down INT NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'candidate',
    first_seen TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_catalog_learned_terms_status
    ON chatbot.catalog_learned_terms (status);

CREATE TABLE IF NOT EXISTS chatbot.catalog_vocab (
    term TEXT PRIMARY KEY,
    freq BIGINT NOT NULL DEFAULT 1,
    source TEXT NOT NULL DEFAULT 'catalog'
);

CREATE INDEX IF NOT EXISTS idx_catalog_tables_name_trgm
    ON chatbot.catalog_tables USING GIN (table_name gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_catalog_tables_desc_trgm
    ON chatbot.catalog_tables USING GIN (description gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_catalog_columns_name_trgm
    ON chatbot.catalog_columns USING GIN (column_name gin_trgm_ops);
