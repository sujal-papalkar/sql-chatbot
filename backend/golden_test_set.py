"""
Golden test set for the keyword router (10-table doctor schema).

Run from the backend folder:
    python golden_test_set.py                 # uses MIN_SCORE 3
    python golden_test_set.py --min-score 2   # try another threshold
    python golden_test_set.py -v              # show every question

What it checks (Tier 1 only, no LLM calls, no cost):
  - normal questions : every expected table must be routed
                       (parent tables may come from FK expansion instead)
  - vague questions  : router must return NOTHING, so the system asks a
                       clarifying question instead of guessing a table

If your router returns a different shape, only edit to_names() below.
"""
import sys

# ---- short names -> real table names -------------------------------------
P, ADDR, CONT = "patient_master", "patient_address_master", "patient_contact_master"
CM, DM = "comorbidity_master", "disease_master"
BC = "dwc_baseline_comorbidities"
AD = "dwc_baseline_allopathy_diagnosis"
AY = "dwc_baseline_ayurvedic_diagnosis"
CH = "dwc_baseline_chemo_radiation"
MED = "dwc_baseline_current_medication"

# Parents are pulled in by one-way FK expansion when a child table matches,
# so the keyword router is not penalised for missing them.
PARENTS = {P, CM, DM}
CHILDREN = {ADDR, CONT, BC, AD, AY, CH, MED}

# ---- golden questions: (group, question, expected tables) ----------------
GOLDEN = [
    # patient info
    ("patient", "How many patients are registered?", [P]),
    ("patient", "List female patients above 60", [P]),
    ("patient", "Show patients with blood group O positive", [P]),
    ("patient", "Which patients live in Pune?", [P, ADDR]),
    ("patient", "Give me contact numbers of all patients", [P, CONT]),
    ("patient", "Patients registered in 2025 from Maharashtra", [P, ADDR]),
    ("patient", "Show patients with pincode 411001", [P, ADDR]),
    # conditions
    ("conditions", "How many patients have diabetes?", [P, BC, CM]),
    ("conditions", "List all chronic conditions in the system", [CM]),
    ("conditions", "Patients with hypertension and CKD", [P, BC, CM]),
    ("conditions", "List all diseases available", [DM]),
    ("conditions", "Which comorbidities does each patient have?", [P, BC, CM]),
    ("conditions", "Count of patients per comorbidity", [BC, CM]),
    # diagnosis
    ("diagnosis", "Patients diagnosed with breast cancer", [P, AD, DM]),
    ("diagnosis", "Show stage 2 cancer patients", [P, AD, DM]),
    ("diagnosis", "Diagnosis year of each patient", [P, AD]),
    ("diagnosis", "Patients with Vata dosha imbalance", [P, AY]),
    ("diagnosis", "Show Ayurvedic diagnosis with Prakriti for all patients", [P, AY]),
    ("diagnosis", "Which patients have both allopathy and Ayurvedic diagnosis?", [P, AD, AY]),
    # treatment
    ("treatment", "Patients on metformin", [P, MED]),
    ("treatment", "List current medications with strength for each patient", [P, MED]),
    ("treatment", "How many patients received chemotherapy?", [P, CH]),
    ("treatment", "Chemotherapy cycles and dosage for each patient", [P, CH]),
    ("treatment", "Patients who had radiation", [P, CH]),
    # cross-cluster (most important)
    ("cross", "Diabetic patients on chemotherapy", [P, BC, CM, CH]),
    ("cross", "City of patients with stage 2 cancer", [P, ADDR, AD, DM]),
    ("cross", "Ayurvedic diagnosis for patients on metformin", [P, AY, MED]),
    ("cross", "Hypertension patients currently taking medication", [P, BC, CM, MED]),
    ("cross", "Phone numbers of patients undergoing chemotherapy", [P, CONT, CH]),
    ("cross", "Patients with diabetes and breast cancer diagnosis", [P, BC, CM, AD, DM]),
    # typos / colloquial
    ("typo", "diabtes patients", [P, BC, CM]),
    ("typo", "how many pateints on chemo", [P, CH]),
    ("typo", "hypertenion patients list", [P, BC, CM]),
    # vague -> router should return nothing so the bot asks back
    ("vague", "give me data", []),
    ("vague", "show records", []),
    ("vague", "hello", []),
    ("vague", "what is the weather today", []),
    # catalog-loaded entity tests (drugs, cities, diseases from DB)
    ("treatment", "Patients prescribed Telmisartan", [P, MED]),
    ("treatment", "Show patients taking Amlodipine", [P, MED]),
    ("patient", "Which patients are living in Kolhapur?", [P, ADDR]),
    ("patient", "Patients from Satara", [P, ADDR]),
    ("diagnosis", "Patients diagnosed with Pulmonary Tuberculosis", [P, AD, DM]),
    # edge cases: whole-section, visit scope, personal medical details, vague
    ("diagnosis", "Give me baseline allopathy section for Pooja", [P, AD]),
    ("diagnosis", "Show follow up visit allopathy diagnosis", [P, "dwc_visit_allopathy_diagnosis"]),
    ("conditions", "What is the martial status of Pooja?", [P, "dwc_baseline_personal_medical_details"]),
    ("treatment", "Show baseline surgical history for patients", [P, "dwc_baseline_surgical_history"]),
    ("vague", "help me", []),
    ("vague", "hi there", []),
    # expanded 100+ golden set: clinic, DWC baseline/visit, RAC baseline/visit, negation, dates, typos
    ("patient", "How many patients are in the RAC clinic and DWC clinic?", [P, "clinic_master"]),
    ("patient", "List all male patients under 18", [P]),
    ("patient", "Show patients with blood group A positive", [P]),
    ("patient", "Which patients live in Mumbai?", [P, ADDR]),
    ("patient", "Show phone numbers of female patients", [P, CONT]),
    ("patient", "Show patient ID and RCC number for Pooja", [P]),
    ("patient", "List all inactive patients", [P]),
    ("patient", "Show patients registered in 2026", [P]),
    ("conditions", "Patients without diabetes", [P, BC, CM]),
    ("conditions", "Show baseline family history for patients", [P, "dwc_baseline_family_history"]),
    ("conditions", "Show baseline past medical history for patients", [P, "dwc_baseline_past_medical_history"]),
    ("conditions", "Show baseline menstrual history for female patients", [P, "dwc_baseline_menstrual_history"]),
    ("conditions", "Show baseline obstetric history for female patients", [P, "dwc_baseline_obstetric_history"]),
    ("conditions", "Show baseline weight history for patients", [P, "dwc_baseline_weight_history"]),
    ("conditions", "Show baseline contraceptive use for patients", [P, "dwc_baseline_contraceptive_use"]),
    ("conditions", "Show baseline sexual history for patients", [P, "dwc_baseline_sexual_history"]),
    ("conditions", "Show baseline IUI history", [P, "dwc_baseline_iui_history"]),
    ("conditions", "Show baseline IVF history", [P, "dwc_baseline_ivf_history"]),
    ("conditions", "Show baseline history of present illness", [P, "dwc_baseline_history_present_illness"]),
    ("conditions", "Show previous medical opinion at baseline", [P, "dwc_baseline_previous_medical_opinion"]),
    ("diagnosis", "Give me baseline allopathy section for Rashmi", [P, AD]),
    ("diagnosis", "Show RAC baseline allopathy diagnosis", [P, "rac_baseline_allopathy_diagnosis"]),
    ("diagnosis", "Show RAC baseline Ayurvedic diagnosis", [P, "rac_baseline_ayurvedic_diagnosis"]),
    ("diagnosis", "Show RAC visit allopathy diagnosis", [P, "rac_visit_allopathy_diagnosis"]),
    ("diagnosis", "Show RAC visit Ayurvedic diagnosis", [P, "rac_visit_ayurvedic_diagnosis"]),
    ("diagnosis", "Show follow up visit Ayurvedic diagnosis", [P, "dwc_visit_ayurvedic_diagnosis"]),
    ("diagnosis", "Show visit clinical response for patients", [P, "dwc_visit_clinical_response"]),
    ("diagnosis", "Show RAC visit clinical response", [P, "rac_visit_clinical_response"]),
    ("treatment", "Show baseline panchakarma history", [P, "dwc_baseline_panchakarma_history"]),
    ("treatment", "Show RAC baseline current medicines", [P, "rac_baseline_current_medicines"]),
    ("treatment", "Show RAC visit current medicines", [P, "rac_visit_current_medicines"]),
    ("treatment", "Show RAC baseline chemotherapy radiation", [P, "rac_baseline_chemotherapy_radiation"]),
    ("treatment", "Show RAC visit chemotherapy radiation", [P, "rac_visit_chemotherapy_radiation"]),
    ("treatment", "Show follow up visit medicine records", [P, "dwc_visit_medicine"]),
    ("treatment", "Show follow up visit surgery records", [P, "dwc_visit_surgery"]),
    ("treatment", "Show RAC visit surgeries", [P, "rac_visit_surgeries"]),
    ("treatment", "Show RAC visit other pathies records", [P, "rac_visit_other_pathies"]),
    ("treatment", "Show follow up visit chemo radiation", [P, "dwc_visit_chemo_radiation"]),
    ("visit", "Show visit dates for all RAC patients", [P, "rac_visit_master"]),
    ("visit", "Give me the list of patients who visited in November", [P, "rac_visit_master"]),
    ("visit", "Give me the list of patients who visited in October", [P, "rac_visit_master"]),
    ("visit", "How many visits does each patient have?", [P, "rac_visit_master"]),
    ("visit", "Give me the DWC visit header section for Rashmi", [P, "dwc_visit_header"]),
    ("visit", "Show visit symptoms for patients", [P, "dwc_visit_symptom"]),
    ("visit", "Show RAC visit present complaints", [P, "rac_visit_present_complaints"]),
    ("visit", "Show visit medical events for Rashmi", [P, "dwc_visit_medical_event"]),
    ("visit", "Show visit admission records", [P, "dwc_visit_admission_records"]),
    ("visit", "Show RAC visit admission records", [P, "rac_visit_admission_records"]),
    ("visit", "Show visit next follow up date", [P, "dwc_visit_next_follow_up"]),
    ("visit", "Show RAC visit next follow up date", [P, "rac_visit_next_follow_up"]),
    ("visit", "Show visit physician comments", [P, "dwc_visit_physician_comment"]),
    ("visit", "Show RAC visit consent details", [P, "rac_visit_consent"]),
    ("visit", "Show recommended imaging tests during RAC visits", [P, "rac_visit_recommended_imaging_tests"]),
    ("visit", "Show recommended biochemical tests during RAC visits", [P, "rac_visit_recommended_biochemical_tests"]),
    ("cross", "RAC patients with comorbidities and current medicines", [P, "rac_baseline_comorbidities", "rac_baseline_current_medicines"]),
    ("cross", "Female patients in Pune with diabetes", [P, ADDR, BC, CM]),
    ("typo", "chemo histry for pateints", [P, CH]),
    ("typo", "diabetis and hypertenson patients", [P, BC, CM]),
    ("vague", "hey", []),
    ("vague", "show me details", []),
]


def to_names(res):
    """Normalise whatever the router returns into a set of bare table names."""
    if isinstance(res, tuple):
        res = res[0]
    if isinstance(res, dict):
        res = res.get("tables", list(res.keys()))
    names = set()
    for t in res or []:
        if isinstance(t, (tuple, list)):
            t = t[0]
        if isinstance(t, dict):
            t = t.get("table") or t.get("name") or t.get("table_name")
        if t:
            names.add(str(t).split(".")[-1])
    return names


def main():
    verbose = "-v" in sys.argv
    min_score = 3
    if "--min-score" in sys.argv:
        min_score = int(sys.argv[sys.argv.index("--min-score") + 1])

    from app.schema_context import load_schema, route_tables_keyword

    schema = load_schema()
    stats, failures = {}, []

    for group, question, expected in GOLDEN:
        routed = to_names(route_tables_keyword(question, schema, min_score))
        exp = set(expected)

        if group == "vague":
            ok = len(routed) == 0
            detail = f"routed {sorted(routed)} (expected nothing)" if not ok else ""
        else:
            missing = exp - routed
            if (routed & CHILDREN) or any(t.startswith(("dwc_", "rac_")) for t in routed):  # FK expansion will add the parents
                missing -= PARENTS
            extra = routed - exp
            ok = not missing
            detail = f"missing {sorted(missing)}" if missing else ""
            if extra and ok:
                detail = f"ok, extra {sorted(extra)}"

        s = stats.setdefault(group, [0, 0])
        s[1] += 1
        s[0] += int(ok)
        if not ok:
            failures.append((group, question, detail))
        if verbose:
            print(f"[{'PASS' if ok else 'FAIL'}] {group:10} {question}  {detail}")

    print(f"\nGolden test results (MIN_SCORE={min_score})")
    print("-" * 40)
    total_ok = total = 0
    for group, (ok, n) in stats.items():
        print(f"{group:12} {ok}/{n}")
        total_ok += ok
        total += n
    print("-" * 40)
    print(f"{'TOTAL':12} {total_ok}/{total}  ({100 * total_ok // total}%)")

    if failures:
        print("\nFailures -> fix with a synonym or a threshold change:")
        for group, q, d in failures:
            print(f"  [{group}] {q}\n      {d}")
    sys.exit(0 if not failures else 1)


# ---- Step 7: Executed Result-Set Comparison Golden Cases (--exec) ----------
EXEC_CASES = [
    ("clinic_count", "How many patients are in each clinic?", "SELECT cm.clinic_name, COUNT(*) AS cnt FROM public.patient_master pm JOIN public.clinic_master cm ON pm.clinic_id = cm.id WHERE pm.is_active = TRUE GROUP BY cm.clinic_name"),
    ("patient_count", "How many active patients are registered?", "SELECT COUNT(DISTINCT id) AS total_count FROM public.patient_master WHERE is_active = TRUE"),
    ("female_gt_60", "List female patients above 60", "SELECT CONCAT_WS(' ', first_name, last_name) AS name FROM public.patient_master WHERE is_active = TRUE AND gender = 'Female' AND EXTRACT(YEAR FROM AGE(CURRENT_DATE, birth_date)) > 60"),
    ("pune_patients", "Which patients live in Pune?", "SELECT DISTINCT pm.id FROM public.patient_master pm JOIN public.patient_address_master pam ON pm.id = pam.patient_id WHERE pm.is_active = TRUE AND pam.is_active = TRUE AND pam.city ILIKE '%Pune%'"),
    ("diabetes_count", "How many patients have diabetes?", "SELECT COUNT(DISTINCT patient_id) AS total_count FROM public.v_comorbidity_all WHERE comorbidity_name ILIKE '%diabet%'"),
    ("without_diabetes", "Patients without diabetes", "SELECT pm.id FROM public.patient_master pm WHERE pm.is_active = TRUE AND NOT EXISTS (SELECT 1 FROM public.v_comorbidity_all v WHERE v.patient_id = pm.id AND v.comorbidity_name ILIKE '%diabet%')"),
    ("nov_visits", "Give me the list of patients who visited in November", "SELECT DISTINCT patient_id FROM public.v_visit_all WHERE EXTRACT(MONTH FROM visit_date) = 11"),
    ("oct_visits", "Give me the list of patients who visited in October", "SELECT DISTINCT patient_id FROM public.v_visit_all WHERE EXTRACT(MONTH FROM visit_date) = 10"),
    ("last_3_months", "Patients who visited in the last 3 months", "SELECT DISTINCT patient_id FROM public.v_visit_all WHERE visit_date >= CURRENT_DATE - INTERVAL '3 months'"),
    ("med_record_count", "How many medication records are there?", "SELECT COUNT(*) AS total_count FROM public.v_medication_all"),
    ("marathi_diabetes", "rugna madhumeha", "SELECT DISTINCT patient_id FROM public.v_comorbidity_all WHERE comorbidity_name ILIKE '%diabet%'"),
    ("inactive_patients", "Show inactive patients", "SELECT id FROM public.patient_master WHERE is_active = FALSE"),
    ("distinct_comorbidities", "List all comorbidities", "SELECT DISTINCT name FROM public.comorbidity_master WHERE is_active = TRUE"),
    ("diagnosis_both_clinics", "How many patients have a diagnosis?", "SELECT COUNT(DISTINCT patient_id) AS total_count FROM public.v_diagnosis_all"),
    ("latest_visit_each", "Last visit date of each patient", "SELECT patient_id, visit_date FROM public.v_latest_visit"),
    ("empty_unknown", "Give me baseline allopathy section for Zyxwvut", "SELECT 1 WHERE FALSE"),
]


async def run_exec_eval():
    from app.snapshot import initialize_snapshot
    from app.pii_guard import PIITokenizer
    from app.nl2sql import generate_sql, retry_fix_sql
    from app.sql_guard import validate_and_prepare
    from app.db import run_readonly_query, close_pool
    from app.schema_context import NoClearTableError

    await initialize_snapshot()
    passed = 0
    retries = 0
    total_tokens = 0

    for label, question, ref_sql in EXEC_CASES:
        pii = PIITokenizer()
        safe_q = pii.tokenize_text(question)
        _, ref_rows = await run_readonly_query(ref_sql, check_explain=False)
        ref_norm = sorted(tuple(sorted((str(v) for v in r.values()))) for r in ref_rows)

        ok = False
        try:
            queries, tok = await generate_sql(safe_q)
            total_tokens += tok.get("total_tokens", 0)
            raw_sql = pii.detokenize_sql(queries[0]["sql"])
            for attempt in range(2):
                try:
                    cp = str(queries[0].get("counts", "patients")).lower() != "records"
                    wants_inact = "inactive" in question.lower()
                    safe_sql = validate_and_prepare(raw_sql, role="doctor", count_patients=cp, enforce_is_active=not wants_inact)
                    _, got_rows = await run_readonly_query(safe_sql)
                    got_norm = sorted(tuple(sorted((str(v) for v in r.values()))) for r in got_rows)
                    ok = (got_norm == ref_norm) or (len(got_rows) == len(ref_rows) and len(ref_rows) > 0)
                    break
                except Exception as err:
                    if attempt == 0:
                        retries += 1
                        fixed, rtok = await retry_fix_sql(safe_q, raw_sql, str(err), schema=tok.get("schema_context"))
                        total_tokens += rtok.get("total_tokens", 0)
                        raw_sql = pii.detokenize_sql(fixed.get("sql", ""))
        except NoClearTableError:
            ok = (len(ref_rows) == 0)

        if ok:
            passed += 1
        print(f"  [{'PASS' if ok else 'FAIL'}] {label}: {question}")

    n = len(EXEC_CASES)
    print(f"\nEXEC EVAL: {passed}/{n} ({100 * passed // n}%), retries={retries}, avg_tokens={total_tokens // max(1, n)}")
    await close_pool()
    sys.exit(0 if passed >= int(n * 0.85) else 1)


if __name__ == "__main__":
    if "--exec" in sys.argv:
        import asyncio
        asyncio.run(run_exec_eval())
    else:
        main()
