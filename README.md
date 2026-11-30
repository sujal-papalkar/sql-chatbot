# Clinical NL2SQL Chatbot

Natural-language-to-SQL analytics service backed by PostgreSQL (`pgvector`, `pg_trgm`) and FastAPI.

## Deployment & Single-Worker Assumption

- Run **one Uvicorn worker** (`WEB_CONCURRENCY=1`, default).
- The in-memory rate limiter (`backend/app/core/rate_limit.py`) and per-process retrieval/SQL caches are process-local. Running multiple Uvicorn workers causes per-worker rate-limit and cache drift; a startup warning is logged if `WEB_CONCURRENCY` or `UVICORN_WORKERS` is greater than `1`.
- Retrieval caches periodically check `catalog_version` in PostgreSQL every `CACHE_VERSION_CHECK_SECONDS` so catalog rebuilds invalidate caches without a server restart.
- When `APP_ENV != "dev"`, PostgreSQL `pgvector` and `vector` embedding columns on `chatbot.catalog_tables`, `chatbot.catalog_columns`, and `chatbot.catalog_values` are required at startup.
