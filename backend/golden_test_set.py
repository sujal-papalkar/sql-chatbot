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
            if routed & CHILDREN:  # FK expansion will add the parents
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


if __name__ == "__main__":
    main()
