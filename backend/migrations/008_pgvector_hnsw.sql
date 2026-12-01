-- 008_pgvector_hnsw.sql
-- Ensures pgvector extension, vector(1536) columns, and HNSW cosine indexes
-- on chatbot.catalog_tables and chatbot.catalog_examples when pgvector is available on the server.

DO $$
DECLARE
    has_vector BOOLEAN;
    tbl TEXT;
BEGIN
    SELECT EXISTS (SELECT 1 FROM pg_available_extensions WHERE name = 'vector') INTO has_vector;
    IF NOT has_vector THEN
        RAISE NOTICE 'pgvector extension is not installed on this PostgreSQL server; skipping vector(1536) & HNSW migration.';
        RETURN;
    END IF;

    EXECUTE 'CREATE EXTENSION IF NOT EXISTS vector';

    FOREACH tbl IN ARRAY ARRAY['catalog_tables', 'catalog_columns', 'catalog_values', 'catalog_examples'] LOOP
        IF EXISTS (
            SELECT 1 FROM information_schema.columns
            WHERE table_schema = 'chatbot' AND table_name = tbl
              AND column_name = 'embedding' AND udt_name <> 'vector'
        ) THEN
            EXECUTE format(
                'ALTER TABLE chatbot.%I ALTER COLUMN embedding TYPE vector(1536) USING embedding::vector(1536)',
                tbl
            );
        END IF;
    END LOOP;

    EXECUTE 'CREATE INDEX IF NOT EXISTS idx_catalog_tables_emb_hnsw ON chatbot.catalog_tables USING hnsw (embedding vector_cosine_ops)';
    EXECUTE 'CREATE INDEX IF NOT EXISTS idx_catalog_columns_emb_hnsw ON chatbot.catalog_columns USING hnsw (embedding vector_cosine_ops)';
    EXECUTE 'CREATE INDEX IF NOT EXISTS idx_catalog_values_emb_hnsw ON chatbot.catalog_values USING hnsw (embedding vector_cosine_ops)';
    EXECUTE 'CREATE INDEX IF NOT EXISTS idx_catalog_examples_emb_hnsw ON chatbot.catalog_examples USING hnsw (embedding vector_cosine_ops)';
END
$$;
