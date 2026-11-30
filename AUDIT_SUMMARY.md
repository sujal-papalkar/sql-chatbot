# Codebase Hardcoding & Edge-Case Audit — Executive Summary

## Executive Summary

A read-only audit of the `sql-chatbot` codebase (`backend/app/**/*.py`, `backend/migrations/*.sql`, and `frontend/src/*`) identified **20 findings** across four classification categories plus **6 edge-case gaps**:

| Category | Count | Summary |
| --- | ---: | --- |
| **A. Legitimate Business Logic** | 4 | SQL safety guards, production role security check, deterministic export intent parsing, and PII regex patterns. |
| **B. Configuration That Should Be Externalized** | 5 | Hardcoded LLM token pricing & timeout, health-check cache TTL, export cleanup TTL, clinic/table-count branding strings, and hardcoded dev JWTs in the frontend. |
| **C. Unnecessary Hardcoding** | 7 | Hardcoded patient/address table & column names, domain classification keywords, `_master` table/column assumptions, explicit clinic/section regexes, domain prompt dictionaries, core column boost lists, and an unrelated chart title. |
| **D. Technical Constraints** | 4 | Conditional `vector(1536)` vs `double precision[]` DDL, nested savepoint around `EXPLAIN (FORMAT JSON)`, and per-event-loop OpenAI client caching. |
| **E. Edge-Case Gaps** | 6 | Clinic scoping bypass on `UNION`/subqueries, unauthenticated file downloads, stubbed vector similarity (`vec_s = 0.0`), multi-worker cache/rate-limit drift, silent export poll timeout, and embedding batch early-exit on error. |

---

## A. Legitimate Business Logic

1. **SQL Read-Only & Column Safety Guards** — `backend/app/sql/guard.py#L21-L40`
   - `BANNED_KEYWORDS`, `COLUMN_DENYLIST`, and blocks on `SELECT *` and `CROSS JOIN`.
   - Enforce read-only analytical querying and prevent sensitive column exposure.

2. **Production Read-Only Role Enforcement** — `backend/app/core/db.py#L72-L82`
   - `check_readonly_role_security()` fails production startup if the database role has `rolsuper=True`.

3. **Deterministic Export Intent Parsing** — `backend/app/conversation/export_intent.py#L14-L39`
   - `_AFFIRMATIVES`, `_FORMAT_MAP`, and `_EXPORT_VERBS` provide fast, deterministic export detection without an extra LLM call.

4. **PII Detection & Masking Patterns** — `backend/app/pii/guard.py#L22-L44`
   - `REG_PATTERN`, `PHONE_PATTERN`, `EMAIL_PATTERN`, and `LOCATION_PATTERN` enforce privacy/compliance rules before text leaves the boundary.

---

## B. Configuration That Should Be Externalized

1. **LLM Token Pricing & Request Timeout** — `backend/app/llm/client.py#L27-L34`, `#L60`
   - Hardcoded token pricing (`0.02`, `0.075`, `0.15`, `2.50`, `10.00`) and `timeout=30.0`.
   - Should move to `Settings` / environment configuration so model pricing updates and timeout tuning do not require code edits.

2. **Health Endpoint LLM Ping Cache TTL** — `backend/app/api/admin.py#L63`
   - Hardcoded `60.0`s cache TTL for `/health` LLM ping.

3. **Export Artifact Cleanup TTL** — `backend/app/export/jobs.py#L24`
   - Hardcoded `max_age_seconds=3600` cleanup TTL.

4. **Clinic Branding & Table Count in UI** — `frontend/src/App.jsx#L222-L868`
   - Hardcoded `"Rasayu Clinic"` and `"474 Rasayu Clinic tables"` in frontend UI text.

5. **Development JWTs in Frontend Source** — `frontend/src/tokens.js#L2-L27`
   - Hardcoded `ROLE_TOKENS` (`doctor`, `clinic_admin`, `admin` with `"Full unrestricted access across all 474 tables"` on line 22).
   - Should be environment-gated or fetched from a dev-only auth endpoint rather than committed in frontend source.

---

## C. Unnecessary Hardcoding

1. **Patient Resolver Table & Column Assumptions** — `backend/app/conversation/patient_resolver.py#L65-L96`
   - Hardcodes `patient_address_master`, `rcc_no`, `first_name`, `middle_name`, `last_name`.
   - Breaks or requires code changes if patient schema or naming changes.

2. **Domain Classification Keyword Rules** — `backend/app/catalog/builder.py#L55-L68`
   - `_classify_domain()` hardcodes `"allopathy"`, `"ayurvedic"`, `"comorbid"`, `"chemo"`, etc.

3. **Patient Root Table Detection** — `backend/app/catalog/builder.py#L286-L287`
   - `patient_root` detection checks `"rcc_no" in cnames and "first_name" in cnames`.

4. **Master Lookup Value Extraction** — `backend/app/catalog/builder.py#L656-L672`
   - `_rebuild_catalog_values()` hardcodes `tbl.endswith("_master")` and column names `name`, `city`, `state`.

5. **Explicit Clinic/Section Scope Regex** — `backend/app/catalog/retrieval.py#L358`, `backend/app/pipeline.py#L424`
   - Hardcoded regex `r"\b(rac|dwc|baseline|visit)\b"` for explicit clinic/section scope detection.

6. **Domain Prompt Dictionary & Core Column Boost List** — `backend/app/answer/composer.py#L31-L37`, `backend/app/catalog/prompt_builder.py#L36`
   - Hardcoded `domain_prompts` dictionary in `composer.py`.
   - Hardcoded column priority list (`rcc_no`, `gender`, `birth_date`, etc.) in `prompt_builder.py`.

7. **Unrelated Export Chart Title** — `backend/app/export/_renderer.py#L346`
   - Hardcoded chart title `"Manufacturing Process Timeline"` in clinical analytics export rendering.

---

## D. Technical Constraints

1. **Conditional Vector Column DDL** — `backend/migrations/002_catalog.sql#L6-L20`
   - Conditional `vector(1536)` vs `double precision[]` DDL depending on `pgvector` availability.

2. **Savepoint Isolation for `EXPLAIN`** — `backend/app/core/db.py#L120-L129`
   - Nested savepoint around `EXPLAIN (FORMAT JSON)` so invalid candidate SQL does not abort the outer transaction.

3. **Per-Event-Loop Async Client Cache** — `backend/app/llm/client.py#L51-L63`
   - `_clients_by_loop` cache avoids cross-event-loop errors when async tasks or tests spin up distinct loops.

---

## E. Edge-Case Gaps

1. **Clinic Scoping Bypass on `UNION` / Subqueries** — `backend/app/sql/guard.py#L67-L86`
   - `_enforce_clinic_scope` is applied only to top-level `exp.Select`, leaving `UNION` branches or subqueries unscoped.

2. **Unauthenticated File Download Endpoint** — `backend/app/api/files.py#L42-L54`
   - `/api/files/download/{filename}` lacks a JWT auth dependency.

3. **Stubbed Vector Similarity in Unified Search** — `backend/app/catalog/linking.py#L216`
   - `vec_s = 0.0` is stubbed out in `unified_search`, disabling vector similarity scoring in that path.

4. **Multi-Worker Rate-Limit & Cache Drift** — `backend/app/core/rate_limit.py`, `backend/app/catalog/retrieval.py#L39-L60`
   - In-memory rate limits and retrieval caches diverge across multiple backend worker processes.

5. **Frontend Export Poll Timeout** — `frontend/src/App.jsx#L135-L147`
   - Polling silently exits after `35 × 800ms` without surfacing a timeout error to the user.

6. **Embedding Batch Early Exit on Error** — `backend/app/catalog/builder.py#L328-L333`
   - A `break` on batch embedding error stops remaining catalog batches from being embedded.

---

## F. Recommended Architecture

- **Metadata-Driven Catalog & Resolver:** Derive patient root tables, display-name columns, lookup tables, domain tags, and clinic/section scopes from database metadata (`catalog_tables`, `catalog_columns`, `catalog_values`, foreign keys) rather than hardcoded table/column names or keyword regexes.
- **Externalized Config:** Move all operational thresholds, TTLs, model pricing, timeouts, and tenant/clinic branding strings into `Settings` (backend) and build/runtime config (frontend).
- **Consistent Security Boundaries:** Apply clinic scoping recursively across AST `Select` / `Union` / subquery nodes in `guard.py` and require JWT authentication on `/api/files/download/{filename}`.

---

## G. Prioritized Action Plan

- **P0 (Security & Correctness):**
  - Enforce `_enforce_clinic_scope` across all `Select` nodes (including `UNION` and subqueries) in `backend/app/sql/guard.py`.
  - Add JWT authentication (and ownership/clinic verification) to `/api/files/download/{filename}` in `backend/app/api/files.py`.
  - Remove or gate dev `ROLE_TOKENS` in `frontend/src/tokens.js` for non-dev builds.
- **P1 (Search & Reliability):**
  - Replace stubbed `vec_s = 0.0` in `backend/app/catalog/linking.py` with real vector scoring or remove the dead score term cleanly.
  - Handle per-batch embedding failures in `backend/app/catalog/builder.py` with retry/skip-and-log instead of `break`.
  - Surface an explicit timeout/retry message in `frontend/src/App.jsx` when export polling exceeds `35 × 800ms`.
- **P2 (Metadata-Driven Refactoring):**
  - Replace hardcoded patient/master/domain/clinic identifiers in `patient_resolver.py`, `builder.py`, `retrieval.py`, `pipeline.py`, `prompt_builder.py`, and `composer.py` with catalog-driven metadata.
  - Fix `"Manufacturing Process Timeline"` in `backend/app/export/_renderer.py`.
- **P3 (Configuration & Multi-Worker Readiness):**
  - Externalize pricing, timeouts, and TTLs (`client.py`, `admin.py`, `jobs.py`) into `Settings`, and move clinic branding in `frontend/src/App.jsx` to config.
  - Back rate limiting and shared caches with Postgres (or externalize worker-coordination expectations) for multi-worker deployments.
