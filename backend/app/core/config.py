from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings

_ENV_FILE = Path(__file__).resolve().parent.parent.parent / ".env"
_DEFAULT_ALLOWED_TABLES = str(Path(__file__).resolve().parent.parent.parent / "context" / "schema_context.json")


class Settings(BaseSettings):
    # --- Environment & Models ---
    app_env: str = "dev"
    openai_api_key: str
    openai_base_url: str | None = None

    # Task-routed models
    intent_model: str = "gpt-4o-mini"
    sql_model: str = "gpt-6.2-sol"
    repair_model: str = "gpt-4o-mini"
    planner_model: str = "gpt-4o-mini"
    embedding_model: str = "text-embedding-3-small"
    # Backwards-compatible aliases (mapped if set in .env)
    openai_model: str = "gpt-4o-mini"
    openai_retry_model: str = "gpt-4o-mini"

    # --- Database (PostgreSQL) ---
    db_connection: str = "postgres"
    db_host: str = "127.0.0.1"
    db_port: int = 5432
    db_user: str = "postgres"
    db_password: str = ""
    db_name: str = "sql_chatbot_rasayu"
    db_readonly_user: str = "chatbot_readonly"
    db_readonly_password: str = "chatbot_readonly_dev_pass"
    db_schemas: str = "public,dwc,rac"

    # --- Auth & Security ---
    jwt_secret: str
    jwt_algorithm: str = "HS256"
    required_role: str = "super_admin"
    allowed_roles: str = "admin,superadmin,clinicadmin,doctor"
    pii_vault_key: str = ""
    clinic_name: str = "Rasayu Clinic"
    public_base_url: str = "http://localhost:8000"

    # --- CORS ---
    cors_origins: str = "http://localhost:5173,http://127.0.0.1:5173"

    # --- Guardrails & Limits ---
    max_rows: int = 10000
    preview_rows: int = 101
    export_max_rows: int = 10000
    query_timeout_seconds: int = 8
    sql_correction_attempts: int = Field(default=2, ge=0, le=5)
    chat_timeout_seconds: float = 40.0
    nl2sql_controlled_projections: bool = False
    nl2sql_typed_plans_enabled: bool = True
    nl2sql_context_expansions: int = Field(default=1, ge=0, le=2)
    explain_max_cost: float = 50000.0
    rate_limit_per_minute: int = 30
    allowed_tables_file: str = _DEFAULT_ALLOWED_TABLES
    min_score: int = 3

    # --- Retrieval, Prompt & Cache Tuning ---
    max_route_tables: int = 8
    prompt_token_budget: int = 6000
    schema_prompt_max_chars: int = 8000
    sql_cache_size: int = 500
    history_turns: int = 6
    followup_short_reply_words: int = 4
    enum_sample_limit: int = 12
    enum_max_distinct: int = 15
    retrieval_min_confidence: float = 0.25
    catalog_scope_patterns: str = ""   # Optional comma-separated fnmatch patterns (e.g. "*baseline*,*visit*,v_*") + FK joins

    # --- Addendum: Noisy Input, Entity Linking, Learning & Verifier ---
    noise_threshold: float = 0.10
    link_accept_score: float = 0.72
    link_margin: float = 0.12
    link_ask_score: float = 0.45
    learn_promote_min: int = 2
    null_column_warn_ratio: float = 0.50
    symspell_max_edit_distance: int = 2
    link_weight_trgm: float = 0.50
    link_weight_stem: float = 0.30
    link_weight_vec: float = 0.20

    # --- Embeddings & Readiness ---
    embed_max_retries: int = 3
    embed_min_coverage: float = 0.80

    # --- Catalog Metadata Discovery (P2) ---
    patient_root_table: str = ""
    patient_reg_column: str = ""
    domain_prefix_min_tables: int = 2
    value_index_max_distinct: int = 300
    catalog_value_refresh_seconds: float = Field(default=300, ge=0)
    catalog_schema_refresh_seconds: float = Field(default=900, ge=0)

    # --- Externalized Pricing, Timeouts & TTLs (P3) ---
    model_pricing: dict[str, dict[str, float]] = {
        "text-embedding-3-small": {"input": 0.02, "output": 0.0},
        "gpt-4o-mini": {"input": 0.15, "output": 0.60},
        "gpt-6.2-sol": {"input": 2.00, "output": 10.00},
        "gpt-4o": {"input": 2.50, "output": 10.00},
    }
    llm_timeout_seconds: float = 30.0
    health_llm_ping_ttl_seconds: float = 60.0
    export_file_ttl_seconds: int = 3600
    cache_version_check_seconds: float = 30.0

    class Config:
        env_file = _ENV_FILE
        extra = "ignore"


settings = Settings()
