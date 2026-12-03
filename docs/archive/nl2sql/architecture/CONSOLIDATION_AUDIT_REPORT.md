# Multi-Agent NL2SQL Consolidation & Audit Report

**Date:** 2026-12-02  
**Branch:** `feature/nl2sql-pgvector-views-and-guards` (consolidated Codex + Antigravity changes)  
**Default Mode:** `NL2SQL_SUPERVISOR_ENABLED=false` (kept disabled by default until supervisor beats baseline on full evaluation)

---

## 1. Requirement-by-Requirement Implementation Audit

| Requirement | Status | Implementation / Notes |
|---|---|---|
| LangGraph Supervisor & Conditional Routing | **Implemented (Flagged)** | `app/agents/supervisor.py`, `app/agents/graph.py`, `app/pipeline.py`, `app/sql/executor.py` |
| Shared Typed State & Agent Contracts | **Consolidated** | `app/agents/state.py`, `app/agents/contracts.py` |
| Four Specialized Agents (Understanding, Retrieval, Generation, Verification) | **Implemented** | `app/agents/{understanding,retrieval,generation,verification}.py` |
| Execution & Token Budgets | **Implemented** | `app/agents/budget.py` (`ProviderBudget`, `nl2sql_turn_provider_calls`, `nl2sql_turn_provider_tokens`, `nl2sql_context_expansions`) |
| Context Coverage Verification | **Implemented** | `app/catalog/requirements.py` (`cover_query_sections`) |
| Dynamic Schema Discovery & View-Lineage Replacement | **Fixed & Verified** | `app/catalog/retrieval.py` (restored `base_to_views` swap + relative score tail pruning) |
| Continuous Learning & Regression Generation (`018`) | **Consolidated** | `app/learning/{failure_capture,feedback,verification,promotion,regression_builder,invalidation}.py`, `migrations/018_verified_sql_regressions.sql` |
| Centralized Sanitized Logging | **Implemented** | `app/core/logger.py` → `logs/chatbot.log`, `logs/agents.log`, `logs/errors.log` |
| Security (JWT, RBAC, Clinic Isolation, PII Vault, AST Guard, Read-Only) | **Verified** | `app/sql/guard.py`, `app/pii/`, `app/core/auth.py`, `app/core/db.py` |
| >90% E2E Accuracy & Full 150-Case Supervisor Superiority | **Remaining** | Supervisor at `40.0%` E2E / `75.0%` exec on 20-case slice (`87/150` prior 150-case run vs `88/150` baseline) |

---

## 2. Duplicate / Conflicting Findings Resolved

1. **`_omitted_grounded_fields` vs. `guard.py` Catch-22 (Fixed)**:
   - `executor.py` demanded raw master columns (e.g. `medicine_generic_master.name`) even when `v_medication_all` already exposed `generic_name`, while `guard.py` forbade joining unified views to lookup/master tables. Fixed in `app/sql/executor.py` so unified views satisfy their covered lookup/master requirements.
2. **Missing View-Lineage Replacement in `retrieval.py` (Fixed)**:
   - A prior merge removed the `base_to_views` replacement loop in `app/catalog/retrieval.py` (leaving only its comment), causing queries to receive 9–10 tables (`rac_baseline_allopathy_diagnosis`, `avayava_drushti_master`, etc.) instead of unified views (`v_diagnosis_all`, `v_patient_summary`). Restored view-lineage replacement and relative-score tail pruning.
3. **Blinded `SQLSchemaError` Repair Loop (Fixed)**:
   - `app/sql/executor.py` masked `SQLSchemaError` messages (such as `Column 'marital_status' does not exist on table 'patient_master'`) as `"SQL structure or schema mismatch"`, causing repeated identical repair failures. Now passes the safe structural `SQLSchemaError` message directly.
4. **False Partial-Word Value Linking (Fixed)**:
   - `app/catalog/linking.py` matched single generic modifiers (`'O+'` → `'O positive'`) to multi-word disease subtypes (`'HER2 Positive Carcinoma'`). Added single-stem dampening on multi-word `catalog_values` entries.
5. **Scattered Learning & Agent Contracts (Consolidated)**:
   - Extracted `app/agents/{contracts,state,graph}.py` and consolidated `app/learning/{failure_capture,feedback,verification,promotion,regression_builder,invalidation}.py` (used by `app/api/admin.py` and `app/pipeline.py`).

---

## 3. Final Consolidated Folder Structure

```text
backend/app/
├── agents/
│   ├── __init__.py
│   ├── budget.py
│   ├── contracts.py
│   ├── generation.py
│   ├── graph.py
│   ├── retrieval.py
│   ├── state.py
│   ├── supervisor.py
│   ├── understanding.py
│   └── verification.py
├── learning/
│   ├── __init__.py
│   ├── failure_capture.py
│   ├── feedback.py
│   ├── invalidation.py
│   ├── promotion.py
│   ├── regression_builder.py
│   └── verification.py
├── catalog/ (builder.py, retrieval.py, linking.py, requirements.py, prompt_builder.py, joins.py, ...)
├── sql/ (generator.py, guard.py, executor.py, clinical_plan.py, repair.py, verifier.py, complexity.py)
├── conversation/ (intent.py, patient_resolver.py, models.py, repo.py, noise.py)
├── core/ (auth.py, config.py, db.py, errors.py, logger.py, logging.py, rate_limit.py)
├── pii/ (guard.py, vault.py)
├── llm/ (client.py, prompts.py, schemas.py)
├── api/ (admin.py, chat.py, conversations.py, feedback.py, files.py, dev.py)
├── pipeline.py
└── main.py
```

---

## 4. Actual Runtime Architecture

```mermaid
flowchart TD
    Q["User Question + Auth + PII Masking"] --> U["Understanding Agent (intent, sections, patient resolver)"]
    U -->|Deterministic Plan| P["Clinical Plan Compiler"]
    U -->|Generative Path| R["Retrieval Agent + Coverage Verification"]
    R -->|Missing Context & Budget| R
    R -->|Covered| G["Generation Agent + JOIN Resolution"]
    P --> GD["Deterministic SQL Guard (sqlglot AST)"]
    G --> GD
    GD -->|Repairable SQLSchemaError| REP["Bounded SQL Repair"]
    REP --> GD
    GD -->|Supervised Mode| V["Independent Verification Agent"]
    V -->|REGENERATE_SQL / Missing Fields| REP
    V -->|RETRIEVE_MORE_CONTEXT| R
    V -->|REPLAN_QUERY| U
    V -->|APPROVE_SQL| EX["Read-Only PostgreSQL Execution"]
    GD -->|Standard Mode| EX
    EX --> RV["Result Verification + Response Composer"]
    EX -->|Failure / Exhausted| FC["learning.failure_capture"]
```

---

## 5. Evaluation, Test & Scalability Results

### Unit, Workflow, Learning, Security & Scalability Tests
- **Core + Agent + Learning + Logger + Retrieval (`pytest`)**: **53 passed** in `12.33s` (`tests/test_feedback_verification.py`, `tests/test_execution_workflow.py`, `tests/test_query_requirements.py`, `tests/test_centralized_logger.py`, `tests/test_clinical_plan.py`, `tests/test_sql_guard.py`, `tests/test_retrieval.py`).
- **Security & Isolation Suite (`pytest`)**: **8 passed** in `2.51s` (`tests/test_sql_guard.py`, `tests/test_pii_vault.py`, `tests/test_conversation_state.py`, `tests/test_p3_config_and_pgvector.py`).
- **600-Table Retrieval Scalability (`test_retrieval_600_tables_under_150ms_p95`)**: **1 passed** in `5.20s` (retrieval P95 `< 150ms`).

### Comparative Evaluation (`golden_v3.yaml`, `--exec-limit 20`)
| Metric | Baseline Initial (`20261202_051438`) | Baseline Post-Fix (`20261202_053207`) | Supervisor Before Fix (`20261202_092025`) | Supervisor After Fix (`20261202_092935`) |
|---|---|---|---|---|
| **Table Precision** | `11.0%` | `22.67%` | `43.19%` | **`43.19%`** |
| **Table F1** | `19.72%` | `36.60%` | `59.39%` | **`59.39%`** |
| **SQL Execution Accuracy** | `80.0%` | `95.0%` | `60.0%` | **`75.0%`** |
| **End-to-End Accuracy** | `40.0%` | **`60.0%`** | `40.0%` | `40.0%` |
| **Mean Retrieval Latency** | `507.0 ms` | `619.5 ms` | `416.6 ms` | **`444.7 ms`** |
| **Mean E2E Latency** | `10.12 s` | `10.47 s` | `11.52 s` | `11.54 s` |
| **P95 E2E Latency** | `15.93 s` | `18.22 s` | `22.19 s` | `21.70 s` |

*(Historical 150-case comparison in `evals/results/supervisor_comparison_20261202.json`: Baseline `88/150 (58.7%)` vs. Supervisor `87/150 (58.0%)`, Unseen `15/20` both.)*

---

## 6. Remaining Blockers & Next Steps
1. **Strict Column Projection & Coverage Mismatches (`40%` → `>90%`)**:
   - Remaining 20-case failures are primarily missing projected display fields (e.g. `city`, `comorbidity_name`, `clinic_name`) and `cover_query_sections` rejecting synonymous terms (e.g. `"contact numbers"` vs `phone_number`).
2. **Full 150-Case & Unseen Re-evaluation**:
   - Re-run `evals/synthetic_e2e.py` (150 golden + 20 unseen) and `evals/run_verified_regressions.py` with `NL2SQL_SUPERVISOR_ENABLED=true` vs `false` after resolving `cover_query_sections` synonym matching and column projection rules.
3. **Keep `NL2SQL_SUPERVISOR_ENABLED=false` by Default**:
   - Supervisor currently adds ~1–4s latency and has lower E2E accuracy (`40%` vs `60%` on the 20-case slice) until the remaining `cover_query_sections` and projection mismatches are resolved.
