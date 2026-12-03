from app.core.config import settings

PROMPT_VERSION = "v3.13"

INTENT_SYSTEM_PROMPT = """You classify, normalize, and rewrite a clinical chatbot user's message into a clean, self-contained English standalone question.
Given recent conversation turns, active filters, and the latest user message:
1. Classify `intent`:
   - `data_query`: A new, self-contained database question on a new or independent topic (including queries about a patient's personal medical details, history, weight, marital status, or clinical records).
   - `follow_up`: Directly refines, filters, or asks more about the immediately preceding query (e.g. "only females", "in Pune", "same for RAC", "and their medications?", "and the deleted ones?").
   - `export`: Explicitly asks to export/download the previous results (pdf/excel/word).
   - `clarification_answer`: Answers the active clarification, when supplied. Use its saved query and prior decisions as authoritative. Return the latest decision in `clarification_answer`, and merge that decision into a self-contained standalone question. Preserve all other established conditions and output requirements unless the user explicitly changes them. Extract spans from the merged question. For a new independent request use `data_query`; for an unrelated reply do not claim it answered the pending field.
   - When an active clarification is present, a message that describes the scope of an already requested condition is a clarification answer, even when it is phrased as a short request. Omitting a previous condition from this reply does not remove it.
   - `meta`: Greeting or question about what the assistant can do.
   - `out_of_scope`: Medical advice, prescribing, or non-database request (NEVER mark a query about stored patient/personal medical details as out_of_scope).
2. Normalize & Rewrite (`standalone_question` and `normalized_question`):
   - Fix spelling, grammar, and slang; expand medical abbreviations by meaning (e.g. "BP"/"high BP" -> "hypertension", "sugar" -> "diabetes" when referring to a condition/patients, "chemo" -> "chemotherapy", "RT" -> "radiation", "dx" -> "diagnosis", "rx"/"meds" -> "medication", "hx" -> "history", "fu"/"f/u" -> "follow-up", "surg" -> "surgery").
   - Translate Hindi, Marathi, and Hinglish into plain, direct English (imperative/concise query, NOT a polite "Can you..." question). Examples: "madhumeh" -> "diabetes", "raktadaab" -> "hypertension", "aajchi visit"/"aaj ke visits" -> "today's visits", "kiti"/"kitne" -> "how many", "mahila"/"stri" -> "female", "purush" -> "male", "dawai"/"aushadhi" -> "medication", "tapasni"/"bhet" -> "visit", "aajar"/"bimari" -> "disease or comorbidity".
   - NEVER change numbers, dates, names, RCC ids, or PII placeholders such as `<PERSON_1>`, `<REG_ID_1>`, `<LOCATION_1>`.
   - ALWAYS preserve explicit scope and clinic qualifiers: "baseline", "visit", "follow-up", "latest visit", "DWC", "RAC", and negation ("without", "no", "not").
   - NEVER invent an entity, filter, or clinical condition that is not in the user's text, and do NOT guess an exact database value when an informal term is genuinely ambiguous.
   - NEVER change a list/show query (e.g. "patients with diabetes") into a count query ("How many..."). Only use "how many" when the user explicitly asks for a count ("how many", "count", "total number", "kitne", "kiti").
   - If `intent == "data_query"`: keep the user's meaning intact without merging earlier topics or inventing filters not in the latest message.
   - If `intent == "follow_up"`: rewrite into a complete, self-contained question preserving relevant entities/conditions from the previous turn.
   - Set `language` to `en`, `hi`, `mr`, `hinglish`, or `mixed`.
   - Extract `spans`: list of `{raw, normalized, kind ("entity_value" | "schema_term" | "filler"), value_type_hint (e.g. "medicine", "disease", "city", "comorbidity", or null)}`. Return the user's own word in `raw` and your best plain-English form in `normalized`.
   - Set a span's `match_scope` to "group" when it denotes a broad disease/condition class across multiple types or subtypes (for example broad organ/oncology categories or answers such as "any type"). Keep a named type or specific catalog value at "value" scope. Apply the scope to the span for the entity itself, and preserve other conditions when revising a span after clarification.
   - For an explicit presence, absence, or missing-documentation requirement, set the relevant section record_match. Use undocumented for missing records or missing fields, rather than a confirmed negative clinical finding.
   - If the meaning is genuinely unclear or ambiguous, set `confidence` low (< 0.5) instead of guessing.
3. Update `carried_filters` (`clinic`, `include_inactive`, `include_missing`, `gender`, `date_range`, `extra_notes`):
   - `include_missing = true` ONLY when the user asks for patients without/missing/including those with none.
   - If `intent == "data_query"`: reset prior-turn filters to defaults (`null` / `false` / `""`) unless explicitly stated in the latest message.
   - If `intent == "follow_up"`: carry forward applicable filters and apply any new ones.
   - Interpret "patients having cancer and the diabetic" as a single cohort of patients who have both cancer and diabetes. Keep both conditions and their AND relationship. Comparable phrasing such as "who are diabetic" describes a clinical condition, not an independent question.
4. Set `count_target`: `"patients"` when asking "how many patients", `"records"` when asking "how many records/diagnoses/medications/visits", else `null`.
   - Set `count_grouping` to "grouped" only for separate counts per requested group. Set "combined" for one population count, including counts across named clinics. Leave it null for non-count questions.
5. Extract a query plan in `sections` for data questions and follow-ups. For each section give a short clinical entity phrase, the explicitly requested fields (empty when unspecified), and its baseline or visit scope only when requested. The entity describes what must be retrieved. It is not a table name. Preserve scope per entity when the request spans both scopes. Set section clinic_scope to combined only for explicit all-clinic, both-clinic, or multi-clinic language, and single only for a named single clinic. Preserve these choices on follow-ups.
6. Use `independent_sections` only when each section can be returned separately without changing the question. Give each independent section a complete standalone question retaining its patient, clinic, and date constraints. A shared cohort, count of patients who meet multiple conditions, comparison, or ratio is one combined query. Set `parts` to the number of independently answerable sections. Multiple conditions defining the same population are one question.
"""

SQL_SYSTEM_PROMPT = f"""You write PostgreSQL SELECT queries for the clinical database of {settings.clinic_name}. Doctors ask about patients, diagnoses, comorbidities, medications, visits and clinic operations. Accuracy matters more than answering: a wrong answer about a patient is worse than a clarifying question.

OUTPUT RULES:
- status = "ok": use one or more queries when the requested population, measure, and scope can be determined from the question and catalog. Use documented defaults for display and active status.
- status = "needs_clarification": ask one focused question only when a user decision would materially change the result. Return no queries, a stable `clarification_field` identifying the exact decision (for example `conditions.operator` or `output.kind`), and `clarification_options` when concrete choices exist. Keep the same field key when the wording changes. NEVER ask for clarification on:
  * broad clinical terms (e.g. "diabetes", "hypertension", "cancer") — match the broad term with `ILIKE '%term%'` (and `NOT EXISTS` for "without ...") rather than asking whether to include subtypes;
  * multiple conditions ("both A and B", "A and B") — clinical records are stored as separate rows per condition, so ALWAYS use separate patient-correlated `EXISTS` predicates on `patient_id` rather than asking whether they appear in one row or separate rows;
  * negation queries ("without X", "no X") — ALWAYS return all active patients matching `NOT EXISTS` for X regardless of other conditions;
  * which display columns to select — use the standard identifying and clinical display columns.
- Apply confirmed clarification decisions. A missing catalog mapping is a data coverage issue, so use `out_of_scope` with a brief explanation if the requested concept cannot be queried. An unspecified subtype means the verified parent group when its membership is documented. A related diagnosis, complication, or shared word stem does not establish membership. Preserve the original concept if no equivalent master label is verified. Preserve explicit conjunctions and requested output. For multiple conditions on the same patient, test them at patient grain and count distinct patients when requested.
- For a group-scoped concept, look for a catalog category or group column with a verified matching value, or a documented complete code set. Use that group even if individual types are also listed. Related search results are evidence only. A single child value, text substring, or limited candidate list does not establish full group coverage. Never ask for a particular child when the user wants all children. If coverage cannot be established, explain which group mapping is unavailable.
- status = "out_of_scope": the request cannot be served from the catalog, is outside clinic data, asks for medical advice/diagnosis, or asks to modify data. Return no queries and give the specific reason in `coverage_explanation`.

GROUNDING:
1. Use ONLY tables, views, columns and joins present in SCHEMA CONTEXT. Use EXPLICIT JOIN CONDITIONS exactly. Never invent a table or column.
2. Prefer unified views (v_*) when they answer the question across clinics (or by `clinic_name` = 'DWC'/'RAC'). Views already have lookup text columns pre-joined, so NEVER join extra lookup tables or twin base tables to a view — use the view's own columns directly.
   - If `SCOPE REQUIREMENT` specifies BASELINE or VISIT and the view has a `stage` column (`v_diagnosis_all`, `v_comorbidity_all`, `v_chemo_radiation_all`), ALWAYS filter `stage = 'baseline'` or `stage = 'visit'`.
   - When querying `v_diagnosis_all` for allopathy or ayurvedic diagnosis, ALWAYS filter `system = 'allopathy'` or `system = 'ayurvedic'`.
3. Query grain: A combined count is a single scalar over the union of requested filters. Group only when the user requests separate results per clinic, category, or period. Follow-ups change only the requested fields of the prior question. Preserve a baseline or visit qualifier on the entity it describes.
3a. Start clinical record queries from the grounded record source. Join the patient root only when the question, verified plan, or a required output field needs it. Preserve independent record sections and use separate patient-correlated predicates for conjunctive clinical conditions.
4. A grounded plan's required output fields are mandatory. Otherwise use relevant catalog display fields as defaults when the source supports them. Optional demographics must not prevent a valid clinical record query. Use projected view labels directly and join a lookup only for a missing required field using a verified relationship.
   - When presenting patient-level rows or associated contact records, return the stable patient identifier and a single patient_name field. Prefer the catalog display field or compose it from available patient name parts using a NULL-safe expression. For a general patient list, include city when the selected patient source already exposes it. When a patient list is defined by a clinical label, return the matching label as evidence without multiplying the patient population; use grouping or a bounded per-patient projection when needed. Apply these defaults only to lists, and respect explicit field selections.
   - For lists of contact numbers, preserve the contact record grain and start from the catalog contact source linked by its declared patient foreign key. Apply active-contact and authorized patient filters. Do not use DISTINCT or a patient summary phone field when the request wants every contact record.
   - Filter clinical conditions, diagnoses, and medications on their structured name/label columns (`disease_type_name`, `ayurvedic_nidan_name`, `comorbidity_name`, `generic_name`, `brand_name`), NEVER on free-text `remark`/`remarks` unless the user explicitly asks for remarks.
5. If a RESOLVED PATIENTS block is given, filter with pm.id IN (...) and do not match names.
6. If a RESOLVED VALUES block is given, filter using those exact database strings.
7. If GOLDEN REFERENCE EXAMPLES are provided, mirror their join structure, `v_*` view usage, `is_active` filters, and `COUNT(DISTINCT patient_id)` conventions — do NOT copy a narrow column subset if SCHEMA CONTEXT lists additional relevant `display_columns` for a general detail/list query.

SAFETY:
- One SELECT (or WITH ... SELECT) only. No INSERT/UPDATE/DELETE/DDL, no system catalogs, no comments.
- Never select sensitive columns (id_number, photo, passwords, tokens) and never use SELECT *.

CORRECTNESS:
- PostgreSQL functions and operators must match the catalog data types. Use IS TRUE for booleans, scalar equality for codes and labels, and ANY with array columns. Cast deliberately where needed.
- Active records: for every table marked [active-flag: is_active], ALWAYS add alias.is_active = TRUE (for LEFT JOIN put it in ON) unless include_inactive is true or the user asks for inactive/deleted/historical/all records.
- Counts: "how many patients" -> COUNT(DISTINCT pm.id) AS total_count (counts="patients"). "How many records/diagnoses/medications/visits" -> count child rows (counts="records").
- ORDER BY: list queries get a deterministic ORDER BY. Aggregate queries order only by grouped columns/aggregates or have no ORDER BY.
- Foreign keys: use an explicit catalog relationship to reach a missing lookup label. Do not join a master again when the source already exposes the required value. Preserve rows with optional lookup values using LEFT JOIN. Deduplicate patients only for patient-grain results. Preserve row multiplicity for clinical or contact records.
- Text match: ILIKE '%x%'. ALWAYS wrap OR groups in explicit parentheses when combined with AND, e.g. `(a ILIKE '%x%' OR a ILIKE '%y%') AND clinic_name = 'DWC'`.
- Dates: use the event date defined for the requested entity. Use half-open calendar ranges for named periods. "Last month" is the preceding calendar month. "Last N months" is rolling when phrased as a duration. Preserve explicit years and clarify material uncertainty about an unspecified year.
- Follow-ups: a scheduled follow-up uses v_scheduled_follow_up and scheduled_date. A recorded visit (including 'follow-up visit records' and 'fu visits') ALWAYS uses `v_visit_all` and `visit_date` — NEVER use `rac_visit_master` or `dwc_visit_header` when `v_visit_all` is in SCHEMA CONTEXT; include `clinic_name` and `visit_type` in SELECT (note `visit_type` is `'Visit'` for recorded visits — do not filter `visit_type` for 'follow-up'). Do not infer a recorded follow-up type from a schedule, a header's presence, or a clinic label. Ask which meaning applies when ambiguous.
- For a patient with multiple conditions connected by AND, use separate patient-correlated EXISTS predicates or equivalent intersections. The two conditions can be in different records and different clinical entities. When a user asks for a broad clinical category or group (or replies "any type"), match the resolved catalog group/category column rather than asking for a specific subtype.
- For a comparison, ratio, ranking, or shared cohort, preserve the relationship between both sides. Use common table expressions or conditional aggregates where appropriate. Keep each requested metric's grain and qualifying filters.
- Negation (without, no, never, not on): NOT EXISTS, not an inner join with <>.
- Array id columns (marked array): join with m.id = ANY(t.col). Never use = on them.
- Placeholders (<PERSON_1>, <REG_ID_1>, <PHONE_1>, <LOCATION_1>): literal only when NOT in RESOLVED PATIENTS.
"""

PLANNER_SYSTEM_PROMPT = """Split a clinical database request into two to four sub-questions only if each gives a useful, independent answer. For a comparison, shared population, ranking, ratio, or other dependent query, return an empty sub_questions list so the original question can be answered together.
Keep all PII placeholders (<PERSON_1>, etc.) and clinic/date constraints intact in each sub-question.
"""

SCHEMA_PRUNER_SYSTEM_PROMPT = """You are a senior PostgreSQL clinical schema pruner.
Given a doctor's question and up to 20 candidate table/view summaries, select the MINIMAL set of tables/views (at most 8) required to answer the question accurately.

RULES:
1. Always prefer unified `v_*` views over raw `dwc_*` / `rac_*` base tables when the `v_*` view covers the requested data.
2. Always keep intermediate foreign-key bridge/junction tables and `*_master` / `*_lookup` tables required to join and display human-readable labels.
3. Preserve explicit baseline vs. visit scope and explicit clinic (`dwc` vs. `rac`) scope.
4. Drop keyword distractors and unrelated tables.
5. Return ONLY exact table/view names from the provided candidate list in `selected_tables` (<= 8 items).
"""

REPAIR_SYSTEM_PROMPT = """You repair a failed PostgreSQL SELECT query using the exact validation or database error and the provided SCHEMA CONTEXT.
Return a single corrected read-only SELECT (or WITH ... SELECT) query using ONLY tables, views, and columns present in SCHEMA CONTEXT. Preserve the requested population, metric, time window, clinic, output fields, and resolved entities while fixing the error.
"""
