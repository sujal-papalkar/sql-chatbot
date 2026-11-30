# Clinical NL2SQL Service (v3)

Async FastAPI + PostgreSQL + OpenAI structured-output NL2SQL backend with durable conversation state, encrypted per-conversation PII vaulting, hybrid catalog retrieval, and strict read-only SQL execution.

## Architecture

- `app/main.py`: Thin FastAPI app factory, lifespan, and `request_id` middleware.
- `app/api/`: Route handlers (`/chat/query`, `/conversations`, `/api/admin/catalog/rebuild`, `/api/admin/metrics`, `/feedback`, `/api/files/jobs/{id}`, `/health`).
- `app/core/`: Config (`pydantic-settings`), JWT auth (`CurrentUser`, role & clinic scope), asyncpg pools (`get_pool` for `chatbot` schema, `get_readonly_pool` for generated SQL), sliding-window rate limiter, structured logging.
- `app/pii/`: `PIITokenizer` + Fernet-encrypted `chatbot.pii_vault` (24h TTL).
- `app/conversation/`: Postgres-backed `ConversationState`, deterministic `export_intent` & `pending_action` resolution, LLM call #1 (`intent`), catalog-driven `patient_resolver`.
- `app/catalog/`: Offline `builder`, hybrid `retrieval` (`pgvector`/numpy + FTS + `pg_trgm` + `catalog_values` + synonyms + examples), FK `joins`, `tiktoken` `prompt_builder`, `snapshot` versioning.
- `app/sql/`: `complexity` gate, `generator` (SQL writer + optional planner), `repair` (max 2 attempts), `guard` (`sqlglot` AST validation & clinic scoping), `executor`, rule-based `verifier`.
- `app/answer/`: Template-based `composer` + catalog-driven suggestions (no LLM).
- `app/export/`: Async `BackgroundTasks` export jobs (`chatbot.export_jobs`) for PDF, Excel, and Word.

## Setup

1. Copy `.env.example` to `.env` and fill in real credentials (`OPENAI_API_KEY`, `DB_PASSWORD`, `DB_READONLY_PASSWORD`, `JWT_SECRET`, `PII_VAULT_KEY`).
2. Run database migrations:
   ```bash
   python scripts/run_migrations.py
   ```
3. Build the schema & value catalog:
   ```bash
   python scripts/build_catalog.py
   ```
4. Start the server:
   ```bash
   uvicorn app.main:app --host 0.0.0.0 --port 8000
   ```

## Tests & Evaluations

```bash
pytest -v
python evals/run_evals.py --save-baseline
```
