# NL2SQL architecture and verification

FastAPI authenticates the request. A turn-level LangGraph workflow loads conversation and catalog context, masks the question, and routes it to a typed plan or an intent node. Dedicated graphs resolve entity links, check ambiguity, compose verified results, and publish the persisted response. A generation graph routes single and independently split questions and owns candidate generation. A schema graph performs retrieval, checks whether clarification is needed, resolves join context, and builds the schema prompt. SQL execution uses a dedicated LangGraph workflow. PostgreSQL persists catalog and conversation state.

## SQL execution workflow

```mermaid
flowchart TD
    Start["FastAPI chat pipeline"] --> Context["Intent, catalog retrieval, linking and joins"]
    Context --> Candidate["Typed compiler or SQL generation"]
    Candidate --> Guard["LangGraph validation node"]
    Guard -->|Allowed| Execute["Read-only execution"]
    Execute -->|Success| Verify["Verify results"]
    Verify --> Answer["Compose response and save turn"]
    Guard -->|Repairable structure| Repair["Bounded SQL correction"]
    Execute -->|Repairable SQLSTATE| Repair
    Repair --> Guard
    Guard -->|Policy rejection| Stop["Return a typed failure"]
    Execute -->|Timeout or infrastructure error| Stop
    Repair -->|Budget exhausted| Stop
```

The old repair loop passed raw SQL errors to the model and could invoke a second regeneration path after exhausting the original budget. The execution graph sends a fixed error category with the tokenized candidate. It revalidates every correction. Authorization errors terminate immediately. Graph tracing is disabled for this workflow.

The existing exact SQL cache now scopes keys to the user, role, conversation, authorized clinics, catalog version, and prompt context. The pipeline admits generated SQL only after clean execution and verification. Cache hits still go through validation and live execution. Migration 014 adds a PostgreSQL cache for validated SQL shapes containing no values or bindings, keyed by the exact context hash and read only while unexpired. The durable cache stores no result rows or user-entered prompt text. SQL with literals stays on the existing process-local path. Migration 016 adds a scoped index for queries with matching normalized intent, schema context, filters, and permissions. Paraphrase reuse also requires an affirmative structured meaning review. Typed visit, scheduling, and diagnosis plans pass clinic, stage, and system values as PostgreSQL bind parameters. Validated model-generated SQL with only an exact resolved clinic filter can also be persisted as a parameterized shape. The clinic is bound from the current request on an exact context hit. Other model-generated values stay outside the durable cache.

Migration 013 adds a generated PostgreSQL full-text document and partial index for non-sensitive catalog columns. Catalog building incorporates database column comments. Retrieval fuses the column matches with existing evidence and prompt construction gives matched columns higher priority. Schema metadata now includes column nullability and comments. Catalog sync prunes removed tables and columns, skips unchanged column writes, and fingerprints relationships and view definitions for invalidation. The existing table embedding pipeline remains in use and changed non-sensitive columns receive their own embeddings when pgvector and the embedding service are available. Retrieval combines those column candidates with lexical evidence.

Production JWT validation requires a user identity and clinic scope for doctor and clinic-admin roles. Migration 015 binds new conversations and their exports to their original role and clinic scope. Legacy conversations without a recorded scope cannot be reopened or exported in production. Patient lookup is clinic-scoped before SQL generation. Name masking looks up only words supplied in the current question, and the intent prompt omits prior answer rows and patient identifiers. SQL validation checks catalog schemas, known patient IDs, and explicit stage constraints. Compound clinical-group requests can also receive a structured meaning review before execution. Production startup rejects privileged generated-query connections. Database row-level security and end-to-end authorization audits remain deployment work.

## Setup and checks

Run from the backend directory using the project virtual environment.

```powershell
python -m pip install -r requirements.txt
python scripts/build_catalog.py
python -m pytest tests/test_execution_workflow.py tests/test_clinical_plan.py tests/test_sql_guard.py -q
```

The catalog command applies migrations 013 through 016 before rebuilding metadata. The server refreshes indexed master and lookup values every 300 seconds by default. Set `CATALOG_VALUE_REFRESH_SECONDS=0` to disable the background refresh. PostgreSQL coordinates workers and excludes overlapping value refreshes and schema writes. Every 900 seconds the schema watcher fingerprints relations, columns, constraints, indexes, and view definitions. It reconciles the catalog only on drift and reuses unchanged embeddings. Set `CATALOG_SCHEMA_REFRESH_SECONDS=0` to disable the watcher. Run `python scripts/build_catalog.py --values-only` for a manual refresh without schema discovery or embedding calls. Point the backend configuration at an authorized test database for evaluation. The evaluation runner defaults to `golden_v3.yaml`. Use `python evals/run_evals.py --help` for dataset and case-limit options. The result comparator checks row multiplicity and the expected fields, and the report includes P95 turn latency.

## Acceptance work remaining

- Broaden eligibility for parameterized model-generated templates beyond exact resolved clinic filters.
- Extend incremental writes to relationship and view metadata. The drift-triggered rebuild still refreshes those metadata sets as a whole.
- Validate all requested SQL semantics and verify production tenant isolation end to end.
- Run and review the 150-case golden v3 suite on an authorized database. It includes reference SQL, conversation setup turns, and refusal cases. Additional coverage is needed for schema mutations, tenant-boundary fixtures, and clinically ambiguous cases.
- Measure end-to-end accuracy, latency, memory, and token usage against a representative authorized test environment.

An isolated PostgreSQL comparison confirmed that 58 deterministic cases matched their reference results on synthetic data. The full 150 cases have not been run against a live model and configured database. Migrations 013 through 016 were exercised individually in isolated PostgreSQL. No configured database was migrated. Production readiness remains unverified.
