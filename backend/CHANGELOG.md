# Changelog — Clinical NL2SQL Accuracy & Scoping Fixes

## Summary of Fixes (Fixes 1–9)

1. **Fix 1 — Data-aware retrieval (empty tables)**
   - Added `row_count` (`BIGINT`) and `row_count_updated_at` (`TIMESTAMPTZ`) to `chatbot.catalog_tables` via `migrations/009_row_count_and_view_clinic_id.sql`.
   - Populated exact `COUNT(*)` for all tables and views in `app/catalog/builder.py`, exposed `row_count` on `CatalogTable` (`app/catalog/models.py`), and loaded it in `_ensure_cache_loaded()` (`app/catalog/retrieval.py`).
   - Down-weighted `row_count == 0` tables (`* 0.20`) in `retrieve_schema()` unless explicitly named in the query.
   - Tagged schema blocks as `[EMPTY: 0 rows]` / `[rows: N]` in `app/catalog/prompt_builder.py` and `prune_schema_candidates()` (`app/sql/generator.py`), and added the `DATA AVAILABILITY RULE` prompt instruction.

2. **Fix 2 — Bad metadata-FK join hints removed**
   - Updated `build_join_graph()` and `resolve_joins_from_fks()` (`app/catalog/joins.py`) to exclude `METADATA_FK_COLUMNS` (`hospital_id`, `clinic_id`, `created_by`, `updated_by`, `deleted_by`, `physician_id`, `user_id`) and `transfer_from_*` (allowing `clinic_id -> clinic_master` only when `clinic_master` is explicitly selected).
   - Blocked view-to-master/lookup join edges in `JoinGraph` and updated prompt wording in `app/catalog/prompt_builder.py` to *"valid foreign key relationships"*.

3. **Fix 3 — Value linking targeting unified view columns**
   - Updated `_rebuild_catalog_values()` in `app/catalog/builder.py` to index distinct `category`/`label` values of all unified views (`v_*`) into `chatbot.catalog_values` and `chatbot.catalog_columns.allowed_values`.
   - Updated `app/catalog/linking.py` with token aliasing (`fu` / `followup` / `follow-up` -> `follow up`), hyphen normalization in `pg_trgm` matching, view-column preference boost, and multi-value prefix-family `ILIKE` resolution.
   - Expanded `_format_table_block()` in `app/catalog/prompt_builder.py` to display full `values=` lists when `<= 30` values.

4. **Fix 4 — Always prefer unified views**
   - Removed the `not clinic_or_scope_explicit` gate in `app/sql/guard.py` and `app/catalog/prompt_builder.py` so covered base tables redirect to `v_*` views regardless of explicit clinic scope, allowing raw base tables only when querying an unexposed column.
   - Included `patient_root` (`patient_master -> v_patient_summary`) in `view_sources` / `base_to_views` (`app/catalog/retrieval.py`).
   - Demoted 67 base-table `chatbot.catalog_examples` and inserted 16 `EXPLAIN`-verified view-first examples.

5. **Fix 5 — Clinic-scope guard across base tables & views**
   - Restricted `clinic_ref` role tagging in `app/catalog/builder.py` to `clinic_id` / `clinic_master` FKs, excluding `transfer_from_*` and `*_clinical_*`.
   - Updated `_clinic_ref_columns()` in `app/sql/guard.py` to prefer `clinic_id` and fail closed on ambiguous multi-column candidates.
   - Added `clinic_id` to all 7 unified views in `scripts/create_clinical_views.sql` and `migrations/009_row_count_and_view_clinic_id.sql` so `_enforce_clinic_scope` and `_verify_clinic_scope` enforce clinic scoping on views.

6. **Fix 6 — Preserve `LEFT JOIN` and lookup `is_active` handling**
   - Gated `_rewrite_left_joins()` in `app/sql/guard.py` on explicit matching/with-record questions (and skipped `lookup`/`master` tables); removed the duplicate `LEFT JOIN -> INNER JOIN` rewrite in `app/sql/verifier.py`.
   - Updated `_enforce_is_active()` in `app/sql/guard.py` to skip views and `LEFT JOIN`ed `lookup`/`master` tables.

7. **Fix 7 — Semantic guard before execution**
   - Added `_validate_semantic_sql()` in `app/sql/guard.py` rejecting view-to-master joins, `ILIKE`/`LIKE` in `JOIN ON`, metadata-only `JOIN ON` clauses, and invalid category/label literals against `allowed_values`.

8. **Fix 8 — Explain zero-row results**
   - Enhanced `_explain_zero_rows()` in `app/sql/verifier.py` to handle `COUNT(*)` queries, empty tables, `is_active` predicates, and `clinic_id` scope predicates, surfacing explanations in `ChatResponse.answer` and `pipeline_trace`.

9. **Fix 9 — Observability & debug CLI**
   - Logged retrieved tables with `row_count`, `prompt_tables`, `guard_rewrites`, and `zero_row_diagnosis` in `app/pipeline.py` (`pipeline_trace` + logger) and `app/sql/executor.py`.
   - Added `scripts/debug_question.py`.

## Files Modified / Added
- `backend/migrations/009_row_count_and_view_clinic_id.sql` (new)
- `backend/scripts/create_clinical_views.sql`
- `backend/scripts/debug_question.py` (new)
- `backend/app/catalog/models.py`
- `backend/app/catalog/builder.py`
- `backend/app/catalog/joins.py`
- `backend/app/catalog/retrieval.py`
- `backend/app/catalog/linking.py`
- `backend/app/catalog/prompt_builder.py`
- `backend/app/sql/generator.py`
- `backend/app/sql/guard.py`
- `backend/app/sql/executor.py`
- `backend/app/sql/verifier.py`
- `backend/app/pipeline.py`
- `backend/tests/test_acceptance_fixes.py` (new)

## Catalog Rebuild Commands
```powershell
cd backend
.\venv\Scripts\python.exe scripts\run_migrations.py
.\venv\Scripts\python.exe scripts\build_catalog.py
```

## Before / After Evaluation (`golden_v2.yaml`)
*(Pending final run results — will update upon completion.)*
