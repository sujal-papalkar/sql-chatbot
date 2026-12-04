import logging
import os
from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
_ENV_FILE = _BACKEND_DIR / ".env"
_DEFAULT_ALLOWED_TABLES = str(_BACKEND_DIR / "context" / "schema_context.json")
_config_log = logging.getLogger("sql_chatbot.config")


class Settings(BaseSettings):
    # --- Environment & Models ---
    # Secure by default: dev-only features (token minting, privileged fallbacks) need APP_ENV=dev.
    app_env: str = "production"
    openai_api_key: str
    openai_base_url: str | None = None

    # Task-routed models
    intent_model: str = "gpt-4o-mini"
    sql_model: str = "gpt-4o-mini"
    repair_model: str = "gpt-4o-mini"
    planner_model: str = "gpt-4o-mini"
    # Model for SQL meaning reviews; empty uses intent_model.
    review_model: str = ""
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
    db_readonly_password: str = ""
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
    chat_timeout_seconds: float = 90.0
    nl2sql_controlled_projections: bool = False
    nl2sql_typed_plans_enabled: bool = True
    # Answer a broad request about one patient's record from prepared queries
    # (baseline record scope only) instead of model-written SQL.
    nl2sql_patient_overview: bool = False
    # How a broad condition word ("diabetes") is matched. "" keeps the strict default: only a
    # verified group mapping is used. "contains": every recorded label containing the word counts,
    # while a specific named type still matches only that type. A clinic decision.
    nl2sql_broad_terms: str = ""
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
    # Optional file listing the exact tables/views in scope (one per line, '#' comments).
    # When set, it replaces CATALOG_SCOPE_PATTERNS and is not expanded through FK joins.
    catalog_scope_file: str = ""
    # Optional fixed record scope ("baseline" or "visit"). Questions explicitly about the
    # other scope are declined; views with a stage column are filtered to this scope.
    nl2sql_record_scope: str = ""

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
        "gpt-6-luna": {"input": 2.00, "output": 10.00},
        "gpt-6.2-sol": {"input": 2.00, "output": 10.00},
        "gpt-4o": {"input": 2.50, "output": 10.00},
    }
    llm_timeout_seconds: float = 30.0
    # GPT-6 models count hidden reasoning inside max_completion_tokens, so each
    # call needs room beyond the size of its visible answer.
    llm_reasoning_headroom_tokens: int = Field(default=4000, ge=0)
    # Optional reasoning effort per task for reasoning models (for example "low" or
    # "medium"); empty keeps the provider default. Measure accuracy before changing it.
    intent_reasoning_effort: str = ""
    sql_reasoning_effort: str = ""
    repair_reasoning_effort: str = ""
    review_reasoning_effort: str = ""
    health_llm_ping_ttl_seconds: float = 60.0
    export_file_ttl_seconds: int = 3600
    cache_version_check_seconds: float = 30.0

    @field_validator("nl2sql_record_scope", mode="before")
    @classmethod
    def _validate_record_scope(cls, v: str) -> str:
        scope = (v or "").strip().lower()
        if scope not in {"", "baseline", "visit"}:
            raise ValueError("NL2SQL_RECORD_SCOPE must be empty, 'baseline' or 'visit'.")
        return scope

    @field_validator("allowed_tables_file", "catalog_scope_file", mode="before")
    @classmethod
    def _resolve_allowed_tables_file(cls, v: str) -> str:
        raw = (v or "").strip()
        if not raw:
            return raw
        p = Path(raw)
        return str(p if p.is_absolute() else (_BACKEND_DIR / p).resolve())

    model_config = SettingsConfigDict(env_file=_ENV_FILE, extra="ignore")


def validate_startup_config() -> None:
    """Validate critical config paths and warn if process env overrides .env."""
    for name, configured in (
        ("ALLOWED_TABLES_FILE", settings.allowed_tables_file),
        ("CATALOG_SCOPE_FILE", settings.catalog_scope_file),
    ):
        if configured and not Path(configured).exists():
            raise FileNotFoundError(f"Configured {name} does not exist: {configured}")
    env = settings.app_env.lower()
    if env not in {"dev", "test", "prod", "production", "staging"}:
        raise ValueError(f"APP_ENV must be one of dev, test, staging, production (got {settings.app_env!r}).")
    if env not in {"dev", "test"}:
        if len(settings.jwt_secret) < 32:
            raise ValueError("JWT_SECRET must be at least 32 characters outside dev.")
        if not settings.pii_vault_key:
            raise ValueError("PII_VAULT_KEY must be set outside dev.")
    _config_log.info(
        "APP_ENV=%s", settings.app_env,
    )
    _config_log.info(
        "Effective LLM models: intent=%s sql=%s repair=%s embedding=%s",
        settings.intent_model,
        settings.sql_model,
        settings.repair_model,
        settings.embedding_model,
    )
    if _ENV_FILE.exists():
        for raw_line in _ENV_FILE.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, env_file_val = line.partition("=")
            key = key.strip()
            env_file_val = env_file_val.strip().strip('"').strip("'")
            if key in os.environ and os.environ[key] != env_file_val:
                _config_log.warning(
                    "Process env var %s overrides .env value.",
                    key,
                )


settings = Settings()
