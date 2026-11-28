from pathlib import Path
from pydantic_settings import BaseSettings

_ENV_FILE = Path(__file__).resolve().parent.parent / ".env"
_DEFAULT_ALLOWED_TABLES = str(Path(__file__).resolve().parent.parent / "context" / "schema_context.json")


class Settings(BaseSettings):
    # --- LLM / OpenAI / Gemini ---
    openai_api_key: str
    openai_base_url: str | None = None
    # Used for SQL generation — gpt-4o-mini, gemini-1.5-flash, gemini-2.0-flash
    openai_model: str = "gpt-4o-mini"
    # Used for NL answer summarisation — gpt-4o-mini is fast & cheap
    nl_answer_model: str = "gpt-4o-mini"

    # --- Database (PostgreSQL) ---
    db_connection: str = "postgres"
    db_host: str = "127.0.0.1"
    db_port: int = 5432
    db_user: str = "postgres"
    db_password: str = ""
    db_name: str = "sql_chatbot_rasayu"

    # --- Auth ---
    # Shared secret (or public key if you sign with RS256) used by the existing
    # Node/Express backend to sign JWTs. This service only ever *verifies*.
    jwt_secret: str
    jwt_algorithm: str = "HS256"
    required_role: str = "super_admin"

    # --- CORS ---
    # Comma-separated list of allowed origins, e.g. "https://app.example.com"
    # Defaults to "*" for local development; always restrict in production.
    cors_origins: str = "*"

    # --- Guardrails ---
    max_rows: int = 10000
    export_max_rows: int = 10000
    query_timeout_seconds: int = 8
    allowed_tables_file: str = _DEFAULT_ALLOWED_TABLES
    min_score: int = 3

    class Config:
        env_file = _ENV_FILE
        extra = "ignore"


settings = Settings()
