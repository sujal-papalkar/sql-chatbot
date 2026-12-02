ALTER TABLE chatbot.catalog_columns
    ADD COLUMN IF NOT EXISTS search_document tsvector GENERATED ALWAYS AS (
        to_tsvector('english', replace(column_name, '_', ' ') || ' ' || coalesce(description, ''))
    ) STORED;

CREATE INDEX IF NOT EXISTS idx_catalog_columns_search
    ON chatbot.catalog_columns USING GIN (search_document)
    WHERE NOT is_sensitive;
