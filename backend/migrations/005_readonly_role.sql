-- 005_readonly_role.sql
-- Ensures a dedicated non-superuser read-only role exists for executing generated SQL,
-- with access strictly limited to clinical schemas and NO access to `chatbot`.

DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'chatbot_readonly') THEN
        CREATE ROLE chatbot_readonly WITH LOGIN PASSWORD 'chatbot_readonly_dev_pass';
    END IF;
END
$$;

GRANT USAGE ON SCHEMA public, dwc, rac TO chatbot_readonly;
GRANT SELECT ON ALL TABLES IN SCHEMA public, dwc, rac TO chatbot_readonly;
ALTER DEFAULT PRIVILEGES IN SCHEMA public, dwc, rac GRANT SELECT ON TABLES TO chatbot_readonly;

-- Explicitly block read-only role from chatbot schema (conversations, pii_vault, etc.)
REVOKE ALL ON SCHEMA chatbot FROM chatbot_readonly;
REVOKE ALL ON ALL TABLES IN SCHEMA chatbot FROM chatbot_readonly;

ALTER ROLE chatbot_readonly SET statement_timeout = '15s';
