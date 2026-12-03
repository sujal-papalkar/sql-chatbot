# Clinical NL2SQL Chatbot

A production-oriented, **Catalog-Driven Hybrid RAG NL2SQL** chatbot for clinical PostgreSQL databases. It translates natural-language clinical questions (English, Hindi, Marathi, and Hinglish) into verified, read-only PostgreSQL queries with strict RBAC, tenant isolation, PII tokenization, and continuous learning.

---

## Features

- **Catalog-Driven Hybrid RAG:** Combines PostgreSQL `tsvector` full-text search, trigram value matching, `pgvector` HNSW semantic embeddings, synonym weights, and verified FK graph expansion (`backend/app/catalog/`).
- **Clinical Value Linking & Typo Normalization:** Resolves medical abbreviations, synonyms, and spelling variants against indexed catalog values (`link_spans`, `SymSpell`, `SnowballStemmer`).
- **Typed Clinical Plans & Structured SQL Generation:** Uses typed query plans (`PatientQueryPlan`, `DiagnosisQueryPlan`, `VisitQueryPlan`) where supported and structured LLM SQL generation with schema coverage verification (`backend/app/sql/`).
- **Deterministic SQLGlot AST Guard & Bounded Repair:** Enforces read-only `SELECT` statements, injects `is_active = TRUE`, enforces clinic-level RBAC predicates, blocks invalid cross-source/lookup joins, validates result sets, and performs bounded repair on errors.
- **PII Vault & Multi-Tenant Isolation:** Tokenizes sensitive patient identifiers (`PIIVaultStore`) before LLM calls and enforces clinic-scoped access per authenticated `CurrentUser`.
- **Continuous Learning & Exports:** Captures failed queries, supports admin verification and example promotion (`backend/app/learning/`), and exports query results to PDF, Excel, and Word (`backend/app/export/`).

---

## Architecture & Workflow

```text
User Question (EN / HI / MR / Hinglish)
      │
      ▼
JWT Auth + Clinic RBAC + Rate Limiter + PII Vault Tokenization
      │
      ▼
Intent Classification, Normalization & Section Planning (app/conversation/intent.py)
      │
      ▼
Patient Resolution & Clinical Value Linking (app/catalog/linking.py)
      │
      ▼
Hybrid Schema Retrieval + Coverage Grounding + FK JOIN Context (app/catalog/)
      │
      ▼
Typed Clinical Plan / Structured SQL Generation (app/sql/clinical_plan.py, generator.py)
      │
      ▼
SQLGlot AST Guard + Bounded Repair + Read-Only PostgreSQL Execution (app/sql/guard.py, executor.py)
      │
      ▼
Result Verification & Answer Composition (app/sql/verifier.py, app/answer/composer.py)
      │
      ▼
Failure Capture, Feedback Verification & Example Promotion (app/learning/)
```

---

## Technology Stack

- **Backend:** Python 3.11+, FastAPI, Uvicorn, Pydantic v2, LangGraph, asyncpg, SQLGlot, OpenAI SDK, PyJWT, Cryptography
- **Database:** PostgreSQL 15+ with `pgvector` and `pg_trgm`
- **Exports & Rendering:** Playwright, Jinja2, Pandas, OpenPyXL, python-docx, Matplotlib
- **Frontend:** React 19, Vite 8, Lucide React
- **Testing & CI:** pytest, pytest-asyncio, GitHub Actions (`.github/workflows/ci.yml`)

---

## Project Structure

```text
.
├── .github/workflows/ci.yml        # CI: syntax compile & offline unit tests
├── .env.example                    # Root environment variable template
├── .gitignore                      # Ignores .env, logs, caches, artifacts, dumps
├── README.md
├── backend/
│   ├── app/
│   │   ├── answer/                 # Clinical response composition
│   │   ├── api/                    # FastAPI routers (chat, conversations, admin, feedback, files, dev)
│   │   ├── catalog/                # Metadata catalog, pgvector/FTS retrieval, linking, joins, prompt builder
│   │   ├── conversation/           # Intent classification, noise handling, patient resolver, repo
│   │   ├── core/                   # Auth/JWT, config, asyncpg pools, errors, centralized logger, rate limit
│   │   ├── export/                 # PDF, Excel, Word export jobs and renderer
│   │   ├── learning/               # Failure capture, verification, example promotion
│   │   ├── llm/                    # OpenAI client, token budget, prompts, Pydantic schemas
│   │   ├── pii/                    # PII detection/masking & Fernet-encrypted vault
│   │   ├── sql/                    # Clinical plans, generator, AST guard, repair, executor, verifier
│   │   ├── main.py                 # FastAPI application entrypoint
│   │   └── pipeline.py             # Main LangGraph NL2SQL turn state machine
│   ├── context/                    # PostgreSQL schema extraction & allowed-table metadata
│   ├── evals/                      # Golden corpora & evaluation runners
│   ├── migrations/                 # Sequential SQL migrations (001–018)
│   ├── scripts/                    # Catalog build, migration runner, readonly role & view scripts
│   ├── templates/                  # HTML report templates for exports
│   ├── tests/                      # Unit, guard, PII, and integration tests
│   ├── create_token.py             # Dev JWT helper script
│   └── requirements.txt
└── frontend/
    ├── src/                        # React chat UI, tokens, styles
    ├── index.html
    ├── package.json
    ├── package-lock.json
    └── vite.config.js
```

---

## Prerequisites & Installation

- **Python:** 3.11+
- **Node.js:** 20+
- **PostgreSQL:** 15+ with `pgvector` (`vector`) and `pg_trgm` extensions available

### 1. Backend Setup

```bash
cd backend
python -m venv venv
# Windows: venv\Scripts\activate
# Linux/macOS: source venv/bin/activate
pip install -r requirements.txt
```

### 2. Frontend Setup

```bash
cd frontend
npm install
```

---

## PostgreSQL Setup & Migrations

1. Ensure PostgreSQL is running and create the target database (default: `rasayu_DB`).
2. Create the read-only execution role used for query execution:

```bash
psql -U postgres -d rasayu_DB -f backend/scripts/create_readonly_role.sql
```

3. Apply migrations (`001` through `018`):

```bash
cd backend
python scripts/run_migrations.py
```

4. Build/refresh the metadata catalog and embeddings:

```bash
python scripts/build_catalog.py
```

---

## Environment Configuration

Copy `.env.example` to `backend/.env` and fill in your credentials (never commit `.env`):

```bash
cp .env.example backend/.env
```

Key variables:
- **LLM:** `OPENAI_API_KEY`, `INTENT_MODEL`, `SQL_MODEL`, `REPAIR_MODEL`, `PLANNER_MODEL`, `EMBEDDING_MODEL`
- **Database:** `DB_HOST`, `DB_PORT`, `DB_NAME`, `DB_USER`, `DB_PASSWORD`, `DB_READONLY_USER`, `DB_READONLY_PASSWORD`, `DB_SCHEMAS`
- **Auth & PII:** `JWT_SECRET`, `JWT_ALGORITHM`, `REQUIRED_ROLE`, `ALLOWED_ROLES`, `PII_VAULT_KEY`
- **Guardrails & Planning:** `MAX_ROWS`, `QUERY_TIMEOUT_SECONDS`, `EXPLAIN_MAX_COST`, `PROMPT_TOKEN_BUDGET`, `NL2SQL_TYPED_PLANS_ENABLED`, `NL2SQL_CONTROLLED_PROJECTIONS`

---

## Running the Application

### Start Backend (FastAPI)

```bash
cd backend
uvicorn app.main:app --reload --host 0.0.0.0 --port 8000
```

### Start Frontend (Vite + React)

```bash
cd frontend
npm run dev
```

---

## API Endpoints & Usage

| Method | Endpoint | Description |
| :--- | :--- | :--- |
| `GET` | `/health` | Health check |
| `POST` | `/chat/query` | Execute natural-language clinical query |
| `GET` | `/conversations` | List user conversations |
| `GET` | `/conversations/{conversation_id}` | Fetch conversation turns |
| `DELETE` | `/conversations/{conversation_id}` | Delete a conversation |
| `POST` | `/feedback` | Submit thumbs-up/down & correction feedback |
| `GET` | `/api/files/jobs/{job_id}` | Poll export job status |
| `GET` | `/api/files/download/{job_id}` | Download generated PDF/Excel/Word export |
| `POST` | `/api/admin/catalog/rebuild` | Rebuild catalog metadata & embeddings |
| `GET` | `/api/admin/metrics` | Query latency, token usage & accuracy metrics |
| `GET` | `/api/admin/turns/{turn_id}/trace` | Inspect turn execution trace |
| `GET` | `/api/admin/feedback` | List submitted feedback |
| `POST` | `/api/admin/feedback/{feedback_id}/verify` | Verify/promote feedback example |
| `GET` | `/api/admin/failures` | List captured pipeline failures |
| `POST` | `/api/dev/token` | Mint a dev JWT (when `APP_ENV=dev`) |

Example query request:

```bash
curl -X POST http://localhost:8000/chat/query \
  -H "Authorization: Bearer <JWT_TOKEN>" \
  -H "Content-Type: application/json" \
  -d '{"message": "Count of active patients per clinic"}'
```

---

## Testing

### Offline Unit & Security Tests (no live DB or OpenAI key required)

```bash
cd backend
pytest -q \
  tests/test_sql_guard.py \
  tests/test_query_requirements.py \
  tests/test_centralized_logger.py \
  tests/test_execution_workflow.py \
  tests/test_feedback_verification.py \
  tests/test_p3_config_and_pgvector.py \
  tests/test_clinical_plan.py \
  tests/test_schema_join_context.py \
  tests/test_intent_rules.py \
  tests/test_group_grounding.py \
  tests/test_export_intent.py \
  tests/test_query_clarification.py
```

### Full Regression Suite (requires local PostgreSQL with migrations applied)

```bash
cd backend
python -m pytest -q
```

### Frontend Build & Lint

```bash
cd frontend
npm run lint
npm run build
```

---

## Verified Benchmark Results & Current Limitations

### Verified Results (20-Case `golden_v3.yaml` Subset, Default Workflow)
- **End-to-End Accuracy:** 60.0% (12/20)
- **SQL Execution Accuracy:** 85.0%
- **Exact Mandatory Table Accuracy:** 100.0%
- **Table Precision / Recall / F1:** 43.61% / 96.67% / 60.11%
- **Mean / P95 E2E Latency:** 14.30 s / 24.56 s
- **Offline Unit & Security Suite:** 128/128 tests passing

### Current Limitations
- **Clinical column projection:** Some comorbidity and medication list queries omit filtered entity columns (e.g., `comorbidity_name`, `generic_name`) from `SELECT`.
- **View-to-lookup joins:** The LLM occasionally attempts to join unified `v_*` views to master/lookup tables (e.g., `disease_type_master`, `clinic_master`), which `guard.py` blocks to preserve view grain.
- **Comorbidity vs. Diagnosis routing on negation/conjunction:** Negative or multi-condition diabetes queries can occasionally route to `v_diagnosis_all` instead of `v_comorbidity_all`.
- **Table precision:** Retrieval recall is high (96.67%), while table precision (43.61%) still includes some secondary candidate tables in the prompt context.
