-- 002_catalog.sql
-- Hybrid schema catalog, FK graph, value index, synonyms, and verified examples in `chatbot` schema.

CREATE SCHEMA IF NOT EXISTS chatbot;
CREATE EXTENSION IF NOT EXISTS pg_trgm;

DO $$
DECLARE
    has_vector BOOLEAN;
    emb_type TEXT;
BEGIN
    SELECT EXISTS (SELECT 1 FROM pg_available_extensions WHERE name = 'vector') INTO has_vector;
    IF has_vector THEN
        EXECUTE 'CREATE EXTENSION IF NOT EXISTS vector';
        emb_type := 'vector(1536)';
    ELSE
        emb_type := 'double precision[]';
    END IF;

    EXECUTE format($tbl$
        CREATE TABLE IF NOT EXISTS chatbot.catalog_tables (
            table_name TEXT PRIMARY KEY,
            schema_name TEXT NOT NULL,
            domain TEXT NOT NULL DEFAULT 'general',
            kind TEXT NOT NULL DEFAULT 'table',
            description TEXT NOT NULL DEFAULT '',
            description_source TEXT NOT NULL DEFAULT 'auto',
            reviewed BOOL NOT NULL DEFAULT FALSE,
            business_rules JSONB NOT NULL DEFAULT '[]'::jsonb,
            is_active_col BOOL NOT NULL DEFAULT FALSE,
            twin_group TEXT NULL,
            text_hash TEXT NOT NULL DEFAULT '',
            embedding %s NULL,
            tsv tsvector,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    $tbl$, emb_type);

    EXECUTE format($tbl$
        CREATE TABLE IF NOT EXISTS chatbot.catalog_columns (
            table_name TEXT NOT NULL REFERENCES chatbot.catalog_tables(table_name) ON DELETE CASCADE,
            column_name TEXT NOT NULL,
            data_type TEXT NOT NULL,
            is_pk BOOL NOT NULL DEFAULT FALSE,
            is_fk BOOL NOT NULL DEFAULT FALSE,
            is_array BOOL NOT NULL DEFAULT FALSE,
            is_sensitive BOOL NOT NULL DEFAULT FALSE,
            description TEXT NOT NULL DEFAULT '',
            allowed_values JSONB NULL,
            text_hash TEXT NOT NULL DEFAULT '',
            embedding %s NULL,
            PRIMARY KEY (table_name, column_name)
        )
    $tbl$, emb_type);

    EXECUTE format($tbl$
        CREATE TABLE IF NOT EXISTS chatbot.catalog_values (
            id BIGSERIAL PRIMARY KEY,
            entity_type TEXT NOT NULL,
            value TEXT NOT NULL,
            normalized_value TEXT NOT NULL,
            target_table TEXT NOT NULL,
            target_column TEXT NOT NULL,
            embedding %s NULL,
            UNIQUE (entity_type, normalized_value, target_table, target_column)
        )
    $tbl$, emb_type);

    EXECUTE format($tbl$
        CREATE TABLE IF NOT EXISTS chatbot.catalog_examples (
            id UUID PRIMARY KEY,
            question TEXT NOT NULL,
            sql TEXT NOT NULL,
            tables TEXT[] NOT NULL DEFAULT '{}',
            verified BOOL NOT NULL DEFAULT TRUE,
            source TEXT NOT NULL DEFAULT 'seed',
            text_hash TEXT NOT NULL DEFAULT '',
            embedding %s NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    $tbl$, emb_type);

    IF has_vector THEN
        EXECUTE 'CREATE INDEX IF NOT EXISTS idx_catalog_tables_emb ON chatbot.catalog_tables USING hnsw (embedding vector_cosine_ops)';
        EXECUTE 'CREATE INDEX IF NOT EXISTS idx_catalog_cols_emb ON chatbot.catalog_columns USING hnsw (embedding vector_cosine_ops)';
        EXECUTE 'CREATE INDEX IF NOT EXISTS idx_catalog_examples_emb ON chatbot.catalog_examples USING hnsw (embedding vector_cosine_ops)';
    END IF;
END
$$;

CREATE TABLE IF NOT EXISTS chatbot.catalog_fks (
    src_table TEXT NOT NULL,
    src_column TEXT NOT NULL,
    dst_table TEXT NOT NULL,
    dst_column TEXT NOT NULL,
    is_one_to_many BOOL NOT NULL DEFAULT TRUE,
    PRIMARY KEY (src_table, src_column, dst_table, dst_column)
);

CREATE TABLE IF NOT EXISTS chatbot.catalog_synonyms (
    keyword TEXT NOT NULL,
    target_table TEXT NOT NULL,
    target_column TEXT NULL,
    weight INT NOT NULL DEFAULT 3,
    source TEXT NOT NULL DEFAULT 'seed',
    PRIMARY KEY (keyword, target_table)
);

CREATE TABLE IF NOT EXISTS chatbot.catalog_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_catalog_tables_tsv ON chatbot.catalog_tables USING GIN (tsv);
CREATE INDEX IF NOT EXISTS idx_catalog_values_trgm ON chatbot.catalog_values USING GIN (normalized_value gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_catalog_synonyms_kw ON chatbot.catalog_synonyms (keyword);
