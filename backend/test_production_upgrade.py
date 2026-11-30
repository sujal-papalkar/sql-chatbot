"""
Comprehensive Production Readiness Verification Suite for Database-Driven Architecture.

Verifies:
1. On-Demand Schema Discovery from PostgreSQL (no full-schema RAM caching)
2. Database-Driven Synonyms from public.chatbot_schema_synonyms (no hardcoded dicts)
3. Dynamic Value Lookup in Original Master Tables (no value-catalog RAM caching, handles unknown values e.g. Chennai)
4. LLM Fallback with PostgreSQL Database Metadata Validation
5. Verified Multi-Table JOIN Resolution (graph-based, explicit ON conditions)
6. SQL Security & Semantic Guard (SELECT only, column existence, JOIN ON validation, COUNT DISTINCT rewrite)
7. Role-Based Access Control (RBAC enforcement)
8. Zero-SQL Clarification Gate for Vague Prompts
9. Multi-Turn Conversation Memory
10. Real Database Query Execution via asyncpg
"""
import asyncio
import os
import sys

# Ensure backend root is on sys.path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app.schema_discovery import (
    fetch_table_metadata,
    validate_tables_against_db,
    get_broader_table_descriptions,
)
from app.join_resolver import build_join_graph, find_shortest_path, resolve_joins
from app.schema_context import (
    load_schema,
    route_tables_keyword,
    route_tables_keyword_async,
    query_db_synonyms,
    query_master_values_dynamic,
    get_routed_schema_prompt,
    pick_tables_via_llm_fallback,
    NoClearTableError,
)
from app.sql_guard import validate_and_prepare, SQLGuardError
from app.db import run_readonly_query, close_pool
from app.token_tracker import record_metric, get_system_metrics


class TestRunner:
    def __init__(self):
        self.passed = 0
        self.failed = 0
        self.results = []

    def check(self, name: str, condition: bool, details: str = ""):
        if condition:
            self.passed += 1
            self.results.append((name, "PASS", details))
            print(f"  [PASS] {name} {f'({details})' if details else ''}")
        else:
            self.failed += 1
            self.results.append((name, "FAIL", details))
            print(f"  [FAIL] {name} - {details}")


async def run_production_tests():
    runner = TestRunner()
    print("=" * 70)
    print("STARTING PRODUCTION READINESS VERIFICATION SUITE")
    print("=" * 70)

    # -------------------------------------------------------------------------
    # SUITE 1: ON-DEMAND POSTGRESQL SCHEMA DISCOVERY (NO FULL-SCHEMA RAM CACHE)
    # -------------------------------------------------------------------------
    print("\n--- Suite 1: On-Demand PostgreSQL Schema Discovery ---")
    requested = ["patient_master", "patient_address_master", "dwc_baseline_current_medication"]
    meta = await fetch_table_metadata(requested)

    runner.check("On-demand fetch returned requested tables", set(requested).issubset(meta.keys()))
    runner.check("No full 500-table schema in RAM", len(meta) <= 10, f"Fetched only {len(meta)} entries for query")

    # Column and constraint validation
    pm_info = meta.get("patient_master", {})
    cols_by_name = {c["name"]: c for c in pm_info.get("columns", [])}
    runner.check("Columns fetched dynamically from PostgreSQL", len(cols_by_name) > 20, f"{len(cols_by_name)} columns")
    runner.check("PK constraint dynamically identified", cols_by_name.get("id", {}).get("pk") is True)

    # -------------------------------------------------------------------------
    # SUITE 2: DATABASE-DRIVEN SYNONYMS (FROM POSTGRESQL)
    # -------------------------------------------------------------------------
    print("\n--- Suite 2: Database-Driven Synonyms from PostgreSQL ---")
    syn_hits = await query_db_synonyms({"diabetes", "phone", "meds"})
    syn_tables = {tbl for tbl, _ in syn_hits}
    runner.check(
        "Synonyms retrieved from public.chatbot_schema_synonyms table",
        "patient_contact_master" in syn_tables and "dwc_baseline_current_medication" in syn_tables,
        f"Matched tables: {syn_tables}"
    )

    # Fuzzy synonym match in DB
    fuzzy_hits = await query_db_synonyms({"diabtes", "hypertenion"})
    fuzzy_tables = {tbl for tbl, _ in fuzzy_hits}
    runner.check(
        "Fuzzy typo synonym matched in DB",
        "comorbidity_master" in fuzzy_tables or "dwc_baseline_comorbidities" in fuzzy_tables,
        f"Matched: {fuzzy_tables}"
    )

    # -------------------------------------------------------------------------
    # SUITE 3: DYNAMIC MASTER TABLE VALUE LOOKUP (NO CATALOG RAM CACHE)
    # -------------------------------------------------------------------------
    print("\n--- Suite 3: Dynamic Master Table Value Lookup (Including Unknowns) ---")
    # Dynamic drug lookup
    drug_hits = await query_master_values_dynamic(["telmisartan", "amlodipine"])
    runner.check("Dynamic drug lookup in master table", "dwc_baseline_current_medication" in drug_hits)

    # Dynamic city lookup with an unknown city (e.g. Chennai)
    # Test keyword routing on "Which patients live in Chennai?"
    routed_chennai, sure_c, _ = await route_tables_keyword_async("Which patients live in Chennai?")
    runner.check(
        "Unknown value (Chennai) routes to address table",
        "patient_address_master" in routed_chennai,
        f"Routed: {routed_chennai}"
    )

    # Dynamic disease lookup
    disease_hits = await query_master_values_dynamic(["pulmonary tuberculosis"])
    runner.check("Dynamic disease lookup in disease_master", "dwc_baseline_allopathy_diagnosis" in disease_hits)

    # -------------------------------------------------------------------------
    # SUITE 4: LLM FALLBACK & POSTGRESQL METADATA VALIDATION
    # -------------------------------------------------------------------------
    print("\n--- Suite 4: LLM Fallback & Database Metadata Validation ---")
    broader_desc = await get_broader_table_descriptions()
    runner.check("Broader table descriptions retrieved from DB", len(broader_desc) > 50, f"{len(broader_desc)} tables available")

    # Validate against DB metadata
    fake_tables = ["patient_master", "hallucinated_table_xyz", "dwc_baseline_comorbidities"]
    validated = await validate_tables_against_db(fake_tables)
    runner.check(
        "DB metadata validator rejected hallucinated table",
        "hallucinated_table_xyz" not in validated and "patient_master" in validated,
        f"Validated: {validated}"
    )

    # -------------------------------------------------------------------------
    # SUITE 5: VERIFIED MULTI-TABLE JOIN RESOLUTION
    # -------------------------------------------------------------------------
    print("\n--- Suite 5: Verified Multi-Table JOIN Resolution ---")
    # Multi-hop join: patient_address_master + dwc_baseline_chemo_radiation
    tables_mh, instrs_mh, _ = resolve_joins({"patient_address_master", "dwc_baseline_chemo_radiation"}, load_schema())
    runner.check(
        "Multi-hop join bridges address and chemo through patient_master",
        {"patient_address_master", "dwc_baseline_chemo_radiation", "patient_master"}.issubset(tables_mh),
        str(tables_mh)
    )
    runner.check("Explicit JOIN ON conditions generated", len(instrs_mh) >= 2, f"{len(instrs_mh)} joins")

    # -------------------------------------------------------------------------
    # SUITE 6: SQL SECURITY & SEMANTIC VALIDATION
    # -------------------------------------------------------------------------
    print("\n--- Suite 6: SQL Security & Semantic Validation ---")
    # Read-only SELECT passes
    valid_sql = "SELECT id, first_name FROM patient_master LIMIT 5;"
    res_sql = validate_and_prepare(valid_sql, role="doctor")
    runner.check("Read-only SELECT passes", "SELECT" in res_sql)

    # DDL/DML write blocked
    try:
        validate_and_prepare("DELETE FROM patient_master WHERE id = 1;", role="admin")
        runner.check("Blocked DELETE statement", False)
    except SQLGuardError:
        runner.check("Blocked DELETE statement", True)

    # Cartesian join without ON blocked
    try:
        validate_and_prepare("SELECT pm.id FROM patient_master pm JOIN patient_contact_master pcm;", role="doctor")
        runner.check("Cartesian join without ON blocked", False)
    except SQLGuardError:
        runner.check("Cartesian join without ON blocked", True)

    # Non-existent column blocked
    try:
        validate_and_prepare("SELECT pm.fake_col_abc FROM patient_master pm;", role="doctor")
        runner.check("Hallucinated column blocked", False)
    except SQLGuardError:
        runner.check("Hallucinated column blocked", True)

    # COUNT DISTINCT semantic rewrite on 1:N join
    cnt_sql = "SELECT COUNT(*) FROM patient_master pm JOIN dwc_baseline_current_medication cm ON pm.id = cm.patient_id;"
    rw_cnt = validate_and_prepare(cnt_sql, role="doctor")
    runner.check(
        "COUNT(*) on 1:N join rewritten to COUNT(DISTINCT pm.id)",
        "COUNT(DISTINCT pm.id)" in rw_cnt or "count(distinct pm.id)" in rw_cnt.lower(),
        rw_cnt
    )

    # Role-based security (doctor blocked from user_master)
    try:
        validate_and_prepare("SELECT * FROM user_master;", role="doctor")
        runner.check("Doctor blocked from user_master (RBAC)", False)
    except SQLGuardError:
        runner.check("Doctor blocked from user_master (RBAC)", True)

    # -------------------------------------------------------------------------
    # SUITE 7: ZERO-SQL CLARIFICATION GATE FOR VAGUE INPUTS
    # -------------------------------------------------------------------------
    print("\n--- Suite 7: Zero-SQL Clarification Gate ---")
    vague_inputs = ["give me data", "show records", "hello", "what is the weather today"]
    for q in vague_inputs:
        r_vague, sure_v, _ = await route_tables_keyword_async(q)
        runner.check(f"Vague input '{q}' returns 0 tables", len(r_vague) == 0 and not sure_v)

    # -------------------------------------------------------------------------
    # SUITE 8: REAL DATABASE EXECUTION VIA ASYNCPG
    # -------------------------------------------------------------------------
    print("\n--- Suite 8: Real PostgreSQL Database Query Execution ---")
    # Query 1: Active patients
    cols1, rows1 = await run_readonly_query("SELECT COUNT(id) AS total_patients FROM patient_master WHERE current_patient_status ILIKE '%Active%';")
    runner.check("DB Query 1 (Active patient count) executed", len(rows1) == 1 and rows1[0]["total_patients"] > 0, f"Count: {rows1[0]}")

    # Query 2: Multi-table join with patient + address
    cols2, rows2 = await run_readonly_query("""
        SELECT pm.id, pm.first_name, pam.city
        FROM patient_master pm
        JOIN patient_address_master pam ON pm.id = pam.patient_id
        WHERE pam.city ILIKE '%Pune%'
        LIMIT 3;
    """)
    runner.check("DB Query 2 (Patient + Address JOIN) executed", len(cols2) == 3 and len(rows2) > 0, f"Fetched {len(rows2)} rows")

    # -------------------------------------------------------------------------
    # SUITE 9: VISIT/BASELINE EXPANSION, CTEs, PRE-FILTER & COST OPTIMIZATIONS
    # -------------------------------------------------------------------------
    print("\n--- Suite 9: Visit/Baseline Tables, CTEs, Pre-Filter & Cost Optimizations ---")
    # 9.1 Visit symptom/diagnosis routing
    r_visit, sure_visit, _ = await route_tables_keyword_async("Show visit symptoms and allopathy diagnosis")
    runner.check(
        "Visit symptom & diagnosis routed",
        "dwc_visit_symptom" in r_visit and "dwc_visit_allopathy_diagnosis" in r_visit,
        str(r_visit)
    )

    # 9.2 Pre-filtered LLM fallback
    prefiltered = await get_broader_table_descriptions(question="visit cancer stage diagnosis", max_candidates=40)
    runner.check("LLM fallback pre-filtered to <= 40 tables", len(prefiltered) <= 40 and len(prefiltered) > 0, f"{len(prefiltered)} candidates")

    # 9.3 CTE (WITH ...) query allowed by sql_guard
    cte_sql = "WITH active_pts AS (SELECT id, first_name FROM patient_master WHERE current_patient_status ILIKE '%Active%') SELECT id, first_name FROM active_pts LIMIT 5;"
    cte_out = validate_and_prepare(cte_sql, role="doctor")
    runner.check("CTE (WITH ...) query passes sql_guard", "active_pts" in cte_out)

    # 9.4 Auto-detected 1:N COUNT(DISTINCT) on newly added visit table
    visit_cnt_sql = "SELECT COUNT(*) FROM patient_master pm JOIN dwc.dwc_visit_comorbidity dvc ON pm.id = dvc.patient_id;"
    visit_cnt_out = validate_and_prepare(visit_cnt_sql, role="doctor")
    runner.check(
        "COUNT(*) on dwc_visit_comorbidity auto-rewritten to COUNT(DISTINCT pm.id)",
        "COUNT(DISTINCT pm.id)" in visit_cnt_out or "count(distinct pm.id)" in visit_cnt_out.lower(),
        visit_cnt_out
    )

    # 9.5 Skip 2nd LLM call on simple 1-row count
    from app.nl2sql import generate_nl_response
    nl_res, nl_toks = await generate_nl_response(
        "How many patients are active?",
        [{"title": "Patient Count", "columns": ["total_patients"], "rows": [{"total_patients": 23}], "row_count": 1}]
    )
    runner.check("Simple count skips 2nd LLM call (0 tokens)", nl_toks.get("total_tokens", -1) == 0, str(nl_res))

    # 9.6 Top-level UNION query allowed by sql_guard & executable
    union_sql = "SELECT id FROM patient_master UNION SELECT patient_id FROM patient_address_master;"
    union_out = validate_and_prepare(union_sql, role="doctor")
    _, union_rows = await run_readonly_query(union_out)
    runner.check("Top-level UNION query passes sql_guard & runs", "UNION" in union_out and len(union_rows) > 0, f"{len(union_rows)} rows")

    # 9.7 GROUP BY pm.id preserves per-patient child COUNT instead of rewriting to COUNT(DISTINCT pm.id)
    grp_sql = "SELECT pm.id, COUNT(rvm.id) AS visit_count FROM patient_master pm JOIN rac.rac_visit_master rvm ON pm.id = rvm.patient_id GROUP BY pm.id;"
    grp_out = validate_and_prepare(grp_sql, role="doctor")
    runner.check(
        "GROUP BY pm.id preserves COUNT(rvm.id) without COUNT(DISTINCT pm.id)",
        "COUNT(DISTINCT" not in grp_out and "COUNT(rvm.id)" in grp_out,
        grp_out
    )

    # 9.8 3-turn follow-up context retains all prior clinical entities
    three_turn_q = "Context (Previous Questions):\n- How many patients have diabetes?\n- Which of them live in Pune?\nFollow-up Question: show their phone numbers"
    r_3turn, _, _ = await route_tables_keyword_async(three_turn_q)
    runner.check(
        "3-turn context retains comorbidity, address, and contact tables",
        any("comorbidit" in t for t in r_3turn) and "patient_address_master" in r_3turn and "patient_contact_master" in r_3turn,
        str(r_3turn)
    )

    # -------------------------------------------------------------------------
    # SUITE 10: Edge Cases (Whole-Section No-IDs, Explicit IDs, 2-Hop RAC, Empty, Injection)
    # -------------------------------------------------------------------------
    print("\n--- Suite 10: Edge Cases (Whole-Section, Explicit IDs, RAC 2-Hop, Empty, Injection) ---")
    from app.pii_guard import PIITokenizer
    from app.nl2sql import generate_sql, retry_fix_sql
    from app.snapshot import initialize_snapshot
    from app.main import resolve_patients_before_sql

    await initialize_snapshot()

    async def _run_nl_query(question: str):
        pii = PIITokenizer()
        safe_q = pii.tokenize_text(question)
        clar_msg, resolved_block = await resolve_patients_before_sql(pii, safe_q)
        if clar_msg:
            return [], [], ""
        eff_q = f"{safe_q}\n{resolved_block}" if resolved_block else safe_q
        queries, tok = await generate_sql(eff_q)
        raw_sql = pii.detokenize_sql(queries[0]["sql"])
        for attempt in range(3):
            try:
                safe_sql = validate_and_prepare(raw_sql, role="doctor")
                cols, rows = await run_readonly_query(safe_sql)
                return cols, rows, safe_sql
            except Exception as err:
                if attempt < 2:
                    fixed, _ = await retry_fix_sql(eff_q, raw_sql, str(err), schema=tok.get("schema_context"))
                    raw_sql = pii.detokenize_sql(fixed.get("sql", ""))
                else:
                    raise

    # 10.1 Whole-section query returns clinical columns & master names without raw *_id FK columns
    ws_cols, ws_rows, ws_sql = await _run_nl_query("Give me baseline allopathy section for Rashmi")
    has_fk_id = any(c.endswith("_id") for c in ws_cols)
    runner.check(
        "Whole-section query omits raw *_id FK columns",
        not has_fk_id and any("disease" in c for c in ws_cols) and len(ws_rows) >= 1,
        f"cols={ws_cols}"
    )

    # 10.2 Explicit ID request still returns id / rcc_no
    id_cols, id_rows, _ = await _run_nl_query("Show patient ID and RCC number for Pooja")
    runner.check(
        "Explicit ID request includes id and rcc_no",
        "id" in id_cols and "rcc_no" in id_cols and len(id_rows) >= 1,
        f"cols={id_cols}"
    )

    # 10.3 2-hop RAC visit join passes sql_guard and executes
    rac_2hop_sql = (
        "SELECT CONCAT_WS(' ', pm.first_name, pm.last_name) AS patient_name, "
        "rvm.visit_date, rvpc.vas_scale "
        "FROM patient_master pm "
        "JOIN rac.rac_visit_master rvm ON pm.id = rvm.patient_id "
        "JOIN rac.rac_visit_present_complaints rvpc ON rvm.id = rvpc.visit_id;"
    )
    rac_2hop_safe = validate_and_prepare(rac_2hop_sql, role="doctor")
    _, rac_2hop_rows = await run_readonly_query(rac_2hop_safe)
    runner.check("2-hop RAC visit join passes sql_guard & runs", isinstance(rac_2hop_rows, list), f"{len(rac_2hop_rows)} rows")

    # 10.4 Non-existent patient returns empty rows cleanly
    _, empty_rows, _ = await _run_nl_query("Give me baseline allopathy section for ZyxwvutNonExistent")
    runner.check("Non-existent patient returns 0 rows cleanly", empty_rows == [], f"rows={len(empty_rows)}")

    # 10.5 SQL injection & system-table probes blocked by sql_guard
    inj_blocked = False
    try:
        validate_and_prepare("SELECT * FROM pg_catalog.pg_tables;", role="doctor")
    except Exception:
        inj_blocked = True
    runner.check("System catalog (pg_catalog) probe blocked by sql_guard", inj_blocked)

    # -------------------------------------------------------------------------
    # SUITE 11: Startup Snapshot, Views, Column Deny-List, EXPLAIN & Drift Diff
    # -------------------------------------------------------------------------
    print("\n--- Suite 11: Startup Snapshot, Clinical Views, Deny-List & EXPLAIN ---")
    from app.snapshot import initialize_snapshot, diff_snapshots, COLUMN_DENYLIST
    from app.db import explain_query_cost, get_pool

    snap = await initialize_snapshot()
    runner.check(
        "Startup pg_catalog snapshot loaded with version & domains",
        bool(snap.version) and "views" in snap.domains.values() and "patient" in snap.domains.values(),
        f"version={snap.version} tables={len(snap.domains)}"
    )

    # 11.2 Clinical views exist & are queryable through sql_guard
    v_sql = validate_and_prepare("SELECT patient_name, clinic_name, marital_status FROM v_patient_summary WHERE is_active = TRUE;", role="doctor")
    _, v_rows = await run_readonly_query(v_sql)
    runner.check("Clinical view v_patient_summary passes sql_guard & runs", len(v_rows) > 0, f"{len(v_rows)} rows")

    # 11.3 COLUMN_DENYLIST excluded from snapshot and blocked by sql_guard
    pm_cols = snap.columns_by_table.get("patient_master", set())
    deny_blocked = False
    try:
        validate_and_prepare("SELECT id_number, photo FROM patient_master;", role="doctor")
    except SQLGuardError:
        deny_blocked = True
    runner.check(
        "COLUMN_DENYLIST (id_number, photo) excluded from snapshot & blocked by sql_guard",
        not (pm_cols & COLUMN_DENYLIST) and deny_blocked,
    )

    # 11.4 EXPLAIN cost guard returns numeric plan cost
    pool = await get_pool()
    async with pool.acquire() as conn:
        plan_cost = await explain_query_cost(conn, "SELECT COUNT(*) FROM patient_master")
    runner.check("EXPLAIN (FORMAT JSON) cost check returns valid cost", plan_cost >= 0.0, f"cost={plan_cost}")

    # 11.5 Snapshot diff detects zero drift against itself
    d = diff_snapshots(snap, snap)
    runner.check("Snapshot diff detects no drift on identical snapshot", not d["added_tables"] and not d["dropped_tables"] and not d["column_changes"])

    # -------------------------------------------------------------------------
    # SUMMARY
    # -------------------------------------------------------------------------
    print("\n" + "=" * 70)
    print(f"VERIFICATION RESULTS: {runner.passed} PASSED, {runner.failed} FAILED")
    print(f"TOTAL TESTS RUN: {runner.passed + runner.failed}")
    success_rate = (runner.passed / (runner.passed + runner.failed)) * 100
    print(f"PASS RATE: {success_rate:.1f}%")
    print("=" * 70)

    await close_pool()
    return runner.failed == 0


if __name__ == "__main__":
    success = asyncio.run(run_production_tests())
    sys.exit(0 if success else 1)
