-- 004_feedback_and_usage.sql
-- Persists user feedback and per-call LLM token/cost accounting in Postgres.

CREATE SCHEMA IF NOT EXISTS chatbot;

CREATE TABLE IF NOT EXISTS chatbot.feedback (
    id UUID PRIMARY KEY,
    turn_id UUID NOT NULL REFERENCES chatbot.turns(id) ON DELETE CASCADE,
    user_id TEXT NOT NULL,
    rating INT NOT NULL,
    comment_tokenized TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_chatbot_feedback_turn
    ON chatbot.feedback (turn_id);

CREATE TABLE IF NOT EXISTS chatbot.token_usage (
    id UUID PRIMARY KEY,
    conversation_id UUID NULL,
    turn_id UUID NULL,
    user_id TEXT,
    call_name TEXT NOT NULL,
    model TEXT NOT NULL,
    prompt_version TEXT,
    prompt_tokens INT NOT NULL DEFAULT 0,
    completion_tokens INT NOT NULL DEFAULT 0,
    total_tokens INT NOT NULL DEFAULT 0,
    cost_usd NUMERIC(12, 6) NOT NULL DEFAULT 0,
    cached BOOL NOT NULL DEFAULT FALSE,
    routing_method TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_chatbot_token_usage_created
    ON chatbot.token_usage (created_at DESC);
