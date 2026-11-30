-- Create a dedicated read-only PostgreSQL role for the SQL Chatbot microservice.
-- Run as a PostgreSQL superuser (e.g. postgres) against rasayu_DB.

DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'chatbot_readonly') THEN
        CREATE ROLE chatbot_readonly WITH LOGIN PASSWORD 'CHANGE_ME_STRONG_PASSWORD';
    END IF;
END
$$;

GRANT CONNECT ON DATABASE "rasayu_DB" TO chatbot_readonly;
GRANT USAGE ON SCHEMA public, dwc, rac TO chatbot_readonly;

-- Grant SELECT on existing tables and views across clinical schemas
GRANT SELECT ON ALL TABLES IN SCHEMA public, dwc, rac TO chatbot_readonly;
GRANT SELECT ON public.v_patient_summary, public.v_diagnosis_all, public.v_comorbidity_all, public.v_medication_all, public.v_visit_all, public.v_latest_visit TO chatbot_readonly;

-- Ensure future tables/views created by migrations are also readable
ALTER DEFAULT PRIVILEGES IN SCHEMA public, dwc, rac GRANT SELECT ON TABLES TO chatbot_readonly;

-- Enforce statement timeout at role level (15 seconds)
ALTER ROLE chatbot_readonly SET statement_timeout = '15s';
