-- 008_pgvector_hnsw.sql
-- Ensures pgvector extension, vector(1536) columns, and HNSW cosine indexes
-- on chatbot.catalog_tables and chatbot.catalog_examples when pgvector is available on the server.

DO $$
DECLARE
    has_vector BOOLEAN;
BEGIN
    SELECT EXISTS (SELECT 1 FROM pg_available_extensions WHERE name = 'vector') INTO has_vector;
    IF NOT has_vector THEN
        RAISE NOTICE 'pgvector extension is not installed on this PostgreSQL server; skipping vector(1536) & HNSW migration.';
        RETURN;
    END IF;

    EXECUTE 'CREATE EXTENSION IF NOT EXISTS vector';

    IF EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = 'chatbot' AND table_name = 'catalog_tables'
          AND column_name = 'embedding' AND udt_name <> 'vector'
    ) THEN
        EXECUTE 'ALTER TABLE chatbot.catalog_tables ALTER COLUMN embedding TYPE vector(1536) USING embedding::vector(1536)';
    END IF;

    IF EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = 'chatbot' AND table_name = 'catalog_examples'
          AND column_name = 'embedding' AND udt_name <> 'vector'
    ) THEN
        EXECUTE 'ALTER TABLE chatbot.catalog_examples ALTER COLUMN embedding TYPE vector(1536) USING embedding::vector(1536)';
    END IF;

    EXECUTE 'CREATE INDEX IF NOT EXISTS idx_catalog_tables_emb_hnsw ON chatbot.catalog_tables USING hnsw (embedding vector_cosine_ops)';
    EXECUTE 'CREATE INDEX IF NOT EXISTS idx_catalog_examples_emb_hnsw ON chatbot.catalog_examples USING hnsw (embedding vector_cosine_ops)';
END
$$;
