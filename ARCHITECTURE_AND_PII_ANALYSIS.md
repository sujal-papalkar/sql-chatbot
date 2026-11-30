# Architecture, Data Flow, and PII Analysis Report
**Target System:** Rasayu Clinic SQL Chatbot & Clinical Analytics Platform  
**Updated:** 2026-11-30  
**Project Location:** `c:\Users\Sujal Papalkar\Downloads\sql-chatbot (2)`  
**Scope:** Production architecture for the 482-table PostgreSQL clinical catalog, NLP intent & normalization, hybrid schema retrieval (FTS + `pg_trgm` + synonyms + FK expansion), multi-turn Fernet-encrypted PII protection, `sqlglot` AST security guard, PDF report export, and 50-question golden evaluation.

---

## 1. End-to-End Production Request Flow

### 1.1 Sequence Flow
```mermaid
sequenceDiagram
    autonumber
    actor User as Doctor (React UI)
    participant API as FastAPI Router (app/api/chat.py)
    participant Pipe as Pipeline (app/pipeline.py)
    participant PII as PII Guard & Vault (app/pii/)
    participant Conv as Intent & Patient Resolver (app/conversation/)
    participant Cat as Catalog, Linking & Retrieval (app/catalog/)
    participant LLM as OpenAI Structured LLM (app/llm/)
    participant Exec as Guard, Repair & Verifier (app/sql/)
    participant DB as PostgreSQL (chatbot_readonly)

    User->>API: POST /chat/query {conversation_id, message} + Bearer JWT
    API->>Pipe: Validate JWT & doctor role (app/core/auth.py)
    Pipe->>PII: Load per-conversation Fernet vault & tokenize_text(message)
    Note over PII: Masks names, RCC IDs, phones, locations -> <PERSON_1>, <REG_ID_1>, etc.

    Pipe->>Conv: classify_intent(safe_message, state)
    Note over Conv: Pure greetings -> meta; export/pending_action -> deterministic;<br/>all real queries -> LLM #1 (intent, normalized_question, spans, carried_filters, scope)

    Pipe->>Conv: resolve_patients_before_sql(pii, message)
    Note over Conv: Token-based match across name_part columns + reg_col;<br/>carries patient_id, patient_reg & clinic across follow-up turns

    Pipe->>Cat: link_spans(spans) & retrieve_schema(effective_q)
    Note over Cat: pg_trgm + Snowball stem + IDF linking; RRF over synonyms,<br/>catalog_values, lexical, PostgreSQL FTS, examples; baseline/visit scope;<br/>view-lineage replacement & FK master expansion (<= 8 tables)

    alt Low Confidence & Unresolved Term
        Pipe-->>User: HTTP 200 Clarification (Zero SQL executed)
    else Schema Ready
        Pipe->>Cat: build_schema_prompt(effective_q, retrieval, record_scope)
        Pipe->>LLM: generate_sql_structured() (or plan_complex_question() if multi-part)
        loop Guard -> Repair (Max 2) -> Execute -> Verify
            Exec->>Exec: validate_and_rewrite_sql() (sqlglot AST, is_active, stage, COUNT(DISTINCT))
            Exec->>DB: run_readonly_query(safe_sql) via chatbot_readonly pool
            Exec->>Exec: verify_and_maybe_retry() (trigram retry, NULL/denylist/scope checks)
        end
        Pipe->>Pipe: compose_answer() (clean text, no raw markdown stars) & detokenize_data()
        Pipe->>PII: Persist encrypted PII vault & tokenized turn in chatbot.*
        Pipe-->>User: ChatResponse (Answer, Tables, SQL, PDF export job if requested)
    end
```

### 1.2 System Workflow Architecture
```mermaid
flowchart TD
    classDef startEnd fill:#E2E8F0,stroke:#334155,stroke-width:2px,color:#000000,font-weight:bold;
    classDef process fill:#BAE6FD,stroke:#0284C7,stroke-width:2px,color:#000000,font-weight:bold;
    classDef security fill:#BBF7D0,stroke:#16A34A,stroke-width:2px,color:#000000,font-weight:bold;
    classDef decision fill:#FEF08A,stroke:#CA8A04,stroke-width:2px,color:#000000,font-weight:bold;
    classDef database fill:#DDD6FE,stroke:#7C3AED,stroke-width:2px,color:#000000,font-weight:bold;
    classDef external fill:#FED7AA,stroke:#EA580C,stroke-width:2px,color:#000000,font-weight:bold;

    A(["1. Doctor Input (React UI)"]):::startEnd --> B["2. JWT Auth (Doctor Role Only)"]:::security
    B --> C["3. PII Guard & Fernet Vault Tokenization"]:::security
    C --> D["4. Noise Analysis & LLM Intent / Normalization"]:::process
    D --> E["5. Token-Based Patient & Clinic Resolution"]:::process
    E --> F{"6. Entity Linking &<br/>Hybrid Schema Retrieval"}:::decision

    F -- "Ambiguous / Unresolved" --> G["Clarification Prompt (Zero SQL)"]:::decision
    F -- "Resolved" --> H["7. Token-Budgeted Prompt Builder<br/>(Baseline/Visit Scope + FK Masters)"]:::process

    H --> I["8. LLM SQL Writer / Planner"]:::external
    I --> J{"9. sqlglot AST Guard<br/>(SELECT-only, is_active, stage, clinic)"}:::security
    J -- "Guard / DB Error (<= 2 retries)" --> K["10. LLM SQL Repair"]:::external
    K --> J
    J -- "Validated" --> L[("11. PostgreSQL Read-Only Pool<br/>(chatbot_readonly)")]:::database
    L --> M["12. Rule-Based Verifier &<br/>Deterministic Answer Composer"]:::process
    M --> N["13. Detokenize & Persist Vault/Turns"]:::security
    N --> O(["14. UI Response & Optional PDF Export"]):::startEnd
```

---

## 2. NLP, Hybrid Schema Retrieval & Scope Architecture

### 2.1 Intent Classification & Query Normalization (`app/conversation/`)
- **No silent first-turn bypass**: Pure greetings (`hi`, `hello`, `namaste`, etc.) are handled deterministically as `meta`, while all substantive queries (including first-turn queries) run through LLM #1 (`INTENT_SYSTEM_PROMPT`) to produce:
  - `intent` (`data_query`, `follow_up`, `export`, `clarification_answer`, `meta`, `out_of_scope`)
  - `normalized_question` & `standalone_question` (expanding medical abbreviations such as `BP`, `chemo`, `fu`, `dx`, `rx`; informal terms like `sugar` -> `diabetes`; and Hindi/Marathi/Hinglish clinical phrasing like `madhumeh`, `kitne`, `dikhao`)
  - `spans` (`entity_value`, `schema_term`, `filler`) for entity linking
  - `carried_filters` (`clinic`, `gender`, `city`, `date_range`, `include_inactive`, `include_missing`, `patient_id`, `patient_reg`)
- **Consistent query propagation**: `effective_q = norm_q or standalone_question` is used uniformly across entity linking, schema retrieval, prompt building, complexity gating, SQL generation, and repair.

### 2.2 Token-Based Patient Resolution (`app/conversation/patient_resolver.py`)
- Resolves `<PERSON_N>` and `<REG_ID_N>` tokens against `patient_master` before SQL generation.
- Supports omitted middle names (e.g., `"shweta patil"` matches `Shweta Manoj Patil`) via per-token `ILIKE` matching across `name_part` columns before falling back to `pg_trgm` / `difflib` disambiguation.
- Extracts the resolved patient's `clinic_ref` code (`DWC` / `RAC`) and persists `patient_id`, `patient_reg`, and `clinic` in `CarriedFilters` so pronoun follow-ups (e.g., `"what is her marital status"`) remain grounded on the same patient and clinic.

### 2.3 Hybrid Catalog Retrieval & Baseline/Visit Scope (`app/catalog/`)
The offline builder ([builder.py](file:///C:/Users/Sujal%20Papalkar/Downloads/sql-chatbot%20(2)/backend/app/catalog/builder.py)) indexes `482` PostgreSQL tables/views, `5,952` columns, `5,764` distinct master values, `269` synonyms, and `96` verified examples in `chatbot.catalog_*`. At query time, [retrieval.py](file:///C:/Users/Sujal%20Papalkar/Downloads/sql-chatbot%20(2)/backend/app/catalog/retrieval.py) fuses:
1. **Linked entity evidence** from [linking.py](file:///C:/Users/Sujal%20Papalkar/Downloads/sql-chatbot%20(2)/backend/app/catalog/linking.py) (`pg_trgm` + Snowball stemmer + IDF weights + approved learned terms; gracefully skips `pgvector` when the `vector` extension or value embeddings are absent).
2. **Catalog synonyms** (`chatbot.catalog_synonyms`).
3. **Value index** (`pg_trgm` over `chatbot.catalog_values`).
4. **PostgreSQL Full-Text Search** (`to_tsvector` / `websearch_to_tsquery` + `ts_rank_cd`) executed in parallel with value lookup.
5. **Stopword-filtered lexical & column scoring** across the in-memory `_CatalogCache`.
6. **Baseline vs. Visit Scope (`detect_record_scope`)**: Boosts baseline tables (or `stage = 'baseline'` on unified views) for baseline queries, and boosts visit/follow-up tables (or `stage = 'visit'`) for visit queries, penalizing out-of-scope twin tables.
7. **View-lineage replacement & FK master expansion**: Replaces covered twin base tables with unified `v_*` views (`v_diagnosis_all`, `v_comorbidity_all`, `v_chemo_radiation_all`, `v_medication_all`, `v_visit_all`, `v_latest_visit`, `v_patient_summary`), and swaps low-scoring tail tables for FK-referenced `master`/`lookup` tables so readable labels can be joined (`<= 8` tables total).

---

## 3. PII Protection, Vault & SQL Security Layers

### 3.1 Reversible Per-Conversation PII Guard (`app/pii/`)
1. **Pre-LLM Tokenization (`PIITokenizer`)**:
   - Masks known patient names (loaded from `patient_master` per `catalog_version`), registration IDs (`RCC-...`), phone numbers, emails, and locations into deterministic placeholders (`<PERSON_1>`, `<REG_ID_1>`, `<PHONE_1>`, `<LOCATION_1>`).
   - No raw patient PII is sent to external LLM endpoints (`INTENT`, `SQL`, `PLANNER`, or `REPAIR`).
2. **Encrypted Persistence (`PIIVaultStore`)**:
   - Token mappings are serialized and encrypted with **Fernet** (`pii_vault_key`) and stored in `chatbot.pii_vault` with a **24-hour TTL**.
   - Multi-turn placeholders (`<PERSON_1>`, etc.) stay consistent across turns in the same conversation.
3. **Post-SQL Detokenization**:
   - `PIITokenizer.detokenize_sql()` restores literals right before read-only PostgreSQL execution; `detokenize_text()` and `detokenize_data()` restore display values only in the authenticated API response and PDF export.

### 3.2 Multi-Layered Database Security (`app/sql/guard.py`, `app/core/db.py`)
- **Access Control**: Doctor-only role access in UI ([tokens.js](file:///C:/Users/Sujal%20Papalkar/Downloads/sql-chatbot%20(2)/frontend/src/tokens.js)) and dev token endpoint ([dev.py](file:///C:/Users/Sujal%20Papalkar/Downloads/sql-chatbot%20(2)/backend/app/api/dev.py)); JWT verification in [auth.py](file:///C:/Users/Sujal%20Papalkar/Downloads/sql-chatbot%20(2)/backend/app/core/auth.py).
- **`sqlglot` AST Guard**:
  - Enforces single-statement `SELECT` / `WITH ... SELECT` / `UNION` only; blocks DDL/DML, `SELECT *`, `CROSS JOIN`, comments, system catalogs (`pg_catalog`, `information_schema`), and `chatbot.*` schema access.
  - Blocks `COLUMN_DENYLIST` (`id_number`, `photo`, `password`, `password_hash`, `salt`, `secret`, `token`, `refresh_token`, `api_key`).
  - Automatically injects `is_active = TRUE`, explicit `stage = 'baseline'`/`'visit'` on unified views when scoped, optional `clinic_id` scoping, `COUNT(DISTINCT parent.id)` on 1:N patient-count joins (including `GROUP BY`), and `LIMIT max_rows`.
- **Dedicated Read-Only DB Pool**: Generated SQL executes exclusively on `chatbot_readonly`, which has no write privileges and no access to the `chatbot` schema.

---

## 4. Answer Composition, UI & PDF Export

- **Deterministic Answer Composer** ([composer.py](file:///C:/Users/Sujal%20Papalkar/Downloads/sql-chatbot%20(2)/backend/app/answer/composer.py)): Formats single-count and multi-row summaries cleanly without raw markdown stars (`**`/`*`), handles single-cell `NULL` values safely (`"No recorded details were found..."`), and avoids LLM hallucination in answer text.
- **React Frontend** ([App.jsx](file:///C:/Users/Sujal%20Papalkar/Downloads/sql-chatbot%20(2)/frontend/src/App.jsx)):
  - Doctor-only workspace with no starter question cards, no suggested follow-up chips, and no like/dislike feedback buttons.
  - Supports **Standard View** and **PDF Report** export only (background jobs via [jobs.py](file:///C:/Users/Sujal%20Papalkar/Downloads/sql-chatbot%20(2)/backend/app/export/jobs.py), [pdf.py](file:///C:/Users/Sujal%20Papalkar/Downloads/sql-chatbot%20(2)/backend/app/export/pdf.py), and [files.py](file:///C:/Users/Sujal%20Papalkar/Downloads/sql-chatbot%20(2)/backend/app/api/files.py)).

---

## 5. Golden Evaluation Suite (`evals/golden_v2.yaml` & `evals/run_evals.py`)

The evaluation suite in [golden_v2.yaml](file:///C:/Users/Sujal%20Papalkar/Downloads/sql-chatbot%20(2)/backend/evals/golden_v2.yaml) validates **50 independently verified questions** (**25 Baseline** + **25 Visit**), covering demographics, diagnoses, comorbidities, medications, surgical history, chemo/radiation, visits, symptoms, complaints, admissions, follow-up dates, negation, typos, abbreviations, Hinglish, and ambiguity.

Measured results from `backend/evals/results/20261130_152342.json`:

| Metric | Measured Result |
|---|---:|
| Intent classification accuracy | **100.0%** |
| Query normalization accuracy | **86.0%** |
| Exact mandatory table retrieval accuracy | **91.67%** |
| Baseline vs. Visit scope accuracy | **100.0%** (25/25, 25/25) |
| SQL execution accuracy | **100.0%** |
| SQL semantic accuracy | **87.50%** |
| Clarification precision / recall | **100.0% / 100.0%** |
| End-to-end accuracy | **88.0%** (44/50) |
| Mean retrieval latency | **118.36 ms** |

---

## 6. Source Code Artifact Map

| Component | Source File Path | Core Functionality |
|---|---|---|
| **FastAPI App & Routers** | `backend/app/main.py`, `backend/app/api/*.py` | Lifespan pools, `/chat/query`, `/conversations`, `/api/files`, `/api/dev/token` (doctor-only). |
| **NL2SQL Pipeline** | `backend/app/pipeline.py` | End-to-end state machine orchestrating PII, intent, patient resolution, retrieval, SQL, and answer composition. |
| **Intent, Noise & Patient Resolver** | `backend/app/conversation/*.py` | Noise analysis, structured intent/normalization, token-based patient & clinic resolution, Postgres turn repo. |
| **PII Guard & Fernet Vault** | `backend/app/pii/guard.py`, `backend/app/pii/vault.py` | Reversible PII tokenization and 24h Fernet-encrypted vault in `chatbot.pii_vault`. |
| **Catalog, Linking & Retrieval** | `backend/app/catalog/*.py` | Offline builder, SymSpell/IDF vocab, `pg_trgm` linking, FTS+RRF retrieval, FK join resolver, `tiktoken` prompt builder. |
| **LLM Client & Prompts** | `backend/app/llm/client.py`, `prompts.py`, `schemas.py` | Structured Pydantic OpenAI wrapper, task model routing, cost accounting, versioned prompts. |
| **SQL Guard, Repair & Verifier** | `backend/app/sql/*.py` | `sqlglot` AST security & semantic guard, complexity gate, max-2 LLM repair, rule-based verifier. |
| **Answer Composer & PDF Export** | `backend/app/answer/composer.py`, `backend/app/export/*.py` | Deterministic clean-text composer and async PDF report generation. |
| **Migrations & Scripts** | `backend/migrations/*.sql`, `backend/scripts/*.py` | Idempotent `chatbot.*` schema migrations, `build_catalog.py`, `create_clinical_views.sql`. |
| **Tests & Golden Evals** | `backend/tests/*.py`, `backend/evals/golden_v2.yaml`, `run_evals.py` | Pytest unit/regression suites and 50-question golden evaluation runner. |
| **React Frontend** | `frontend/src/App.jsx`, `frontend/src/tokens.js` | Doctor-only clinical analytics UI with Standard View & PDF Report export. |
