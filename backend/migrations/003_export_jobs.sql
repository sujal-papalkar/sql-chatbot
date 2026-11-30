-- 003_export_jobs.sql
-- Persists asynchronous export jobs for PDF, Excel, and Word generation.

CREATE SCHEMA IF NOT EXISTS chatbot;

CREATE TABLE IF NOT EXISTS chatbot.export_jobs (
    id UUID PRIMARY KEY,
    user_id TEXT NOT NULL,
    conversation_id UUID NOT NULL REFERENCES chatbot.conversations(id) ON DELETE CASCADE,
    turn_id UUID NOT NULL REFERENCES chatbot.turns(id) ON DELETE CASCADE,
    format TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    file_path TEXT NULL,
    file_name TEXT NULL,
    error TEXT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at TIMESTAMPTZ NULL
);

CREATE INDEX IF NOT EXISTS idx_chatbot_export_jobs_user
    ON chatbot.export_jobs (user_id, created_at DESC);
