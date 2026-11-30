-- 007_addendum2.sql
-- Adds view lineage table (catalog_view_sources), IDF doc_freq on catalog_vocab,
-- and pipeline_trace on chatbot.turns.

CREATE TABLE IF NOT EXISTS chatbot.catalog_view_sources (
    view_name TEXT NOT NULL,
    base_table TEXT NOT NULL,
    branch_idx INT NOT NULL DEFAULT 0,
    PRIMARY KEY (view_name, base_table, branch_idx)
);

CREATE INDEX IF NOT EXISTS idx_catalog_view_sources_base
    ON chatbot.catalog_view_sources (base_table);

ALTER TABLE chatbot.catalog_vocab
    ADD COLUMN IF NOT EXISTS doc_freq INT NOT NULL DEFAULT 1;

ALTER TABLE chatbot.turns
    ADD COLUMN IF NOT EXISTS pipeline_trace JSONB NULL;
