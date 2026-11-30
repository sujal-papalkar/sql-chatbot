from pathlib import Path
from pydantic_settings import BaseSettings

_ENV_FILE = Path(__file__).resolve().parent.parent / ".env"
_DEFAULT_ALLOWED_TABLES = str(Path(__file__).resolve().parent.parent / "context" / "schema_context.json")


class Settings(BaseSettings):
    # --- Environment & Models ---
    app_env: str = "dev"
    openai_api_key: str
    openai_base_url: str | None = None
    # Used for SQL generation — gpt-4o-mini, gemini-1.5-flash, gemini-2.0-flash
    openai_model: str = "gpt-4o-mini"
    # Cheaper model for routing / NL summaries; stronger model for retries
    openai_routing_model: str = "gpt-4o-mini"
    openai_retry_model: str = "gpt-4o-mini"
    # Used for NL answer summarisation — gpt-4o-mini is fast & cheap
    nl_answer_model: str = "gpt-4o-mini"

    # --- Database (PostgreSQL) ---
    db_connection: str = "postgres"
    db_host: str = "127.0.0.1"
    db_port: int = 5432
    db_user: str = "postgres"
    db_password: str = ""
    db_name: str = "sql_chatbot_rasayu"
    # Comma-separated list of PostgreSQL schemas to discover tables from.
    # Add new clinic/module schemas here without changing any Python code.
    db_schemas: str = "public,dwc,rac"

    # --- Auth ---
    # Shared secret (or public key if you sign with RS256) used by the existing
    # Node/Express backend to sign JWTs. This service only ever *verifies*.
    jwt_secret: str
    jwt_algorithm: str = "HS256"
    required_role: str = "super_admin"
    allowed_roles: str = "admin,superadmin,clinicadmin,doctor"
    clinic_name: str = "Rasayu Clinic"

    # --- CORS ---
    # Comma-separated list of allowed origins, e.g. "https://app.example.com"
    cors_origins: str = "http://localhost:5173,http://127.0.0.1:5173"

    # --- Guardrails & Limits ---
    max_rows: int = 10000
    preview_rows: int = 101
    export_max_rows: int = 10000
    query_timeout_seconds: int = 8
    explain_max_cost: float = 50000.0
    rate_limit_per_minute: int = 30
    allowed_tables_file: str = _DEFAULT_ALLOWED_TABLES
    min_score: int = 3
    # Routing / schema assembly tuning — override in .env without code changes
    max_route_tables: int = 6          # max tables passed to schema prompt
    schema_prompt_max_chars: int = 8000  # character budget for schema prompt block
    llm_fallback_candidates: int = 40  # max candidates shown to LLM fallback
    fuzzy_cutoff_synonym: float = 0.76  # difflib cutoff for synonym fuzzy match
    fuzzy_cutoff_table: float = 0.78   # difflib cutoff for table-name fuzzy match
    history_turns: int = 2             # how many prior user turns to include as context
    followup_short_reply_words: int = 4  # questions <= this word count treated as follow-up
    enum_sample_limit: int = 12        # max distinct values sampled per enum column
    enum_max_distinct: int = 15        # skip sampling when pg_stats n_distinct > this

    class Config:
        env_file = _ENV_FILE
        extra = "ignore"


settings = Settings()
