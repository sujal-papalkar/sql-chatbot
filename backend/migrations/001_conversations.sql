-- 001_conversations.sql
-- Creates the isolated `chatbot` schema and durable conversation state tables.

CREATE SCHEMA IF NOT EXISTS chatbot;

CREATE TABLE IF NOT EXISTS chatbot.schema_migrations (
    filename TEXT PRIMARY KEY,
    applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS chatbot.conversations (
    id UUID PRIMARY KEY,
    user_id TEXT NOT NULL,
    role TEXT NOT NULL,
    title TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_result_turn_id UUID NULL,
    pending_action JSONB NULL,
    state JSONB NOT NULL DEFAULT '{}'::jsonb
);

CREATE INDEX IF NOT EXISTS idx_chatbot_conversations_user_updated
    ON chatbot.conversations (user_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS chatbot.turns (
    id UUID PRIMARY KEY,
    conversation_id UUID NOT NULL REFERENCES chatbot.conversations(id) ON DELETE CASCADE,
    idx INT NOT NULL,
    role TEXT NOT NULL,
    text_tokenized TEXT NOT NULL,
    intent TEXT,
    standalone_question TEXT,
    sql JSONB,
    tables TEXT[],
    filters JSONB,
    row_count INT NOT NULL DEFAULT 0,
    truncated BOOL NOT NULL DEFAULT FALSE,
    latency_ms INT NOT NULL DEFAULT 0,
    step_timings JSONB,
    prompt_tokens INT NOT NULL DEFAULT 0,
    completion_tokens INT NOT NULL DEFAULT 0,
    cost_usd NUMERIC(12, 6) NOT NULL DEFAULT 0,
    model_versions JSONB,
    snapshot_version TEXT,
    error TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_chatbot_turns_conv_idx
    ON chatbot.turns (conversation_id, idx);

CREATE TABLE IF NOT EXISTS chatbot.turn_results (
    turn_id UUID NOT NULL REFERENCES chatbot.turns(id) ON DELETE CASCADE,
    table_idx INT NOT NULL,
    title TEXT,
    columns JSONB NOT NULL,
    rows JSONB NOT NULL,
    row_count INT NOT NULL DEFAULT 0,
    PRIMARY KEY (turn_id, table_idx)
);

CREATE TABLE IF NOT EXISTS chatbot.pii_vault (
    conversation_id UUID PRIMARY KEY REFERENCES chatbot.conversations(id) ON DELETE CASCADE,
    payload BYTEA NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_chatbot_pii_vault_expires
    ON chatbot.pii_vault (expires_at);
