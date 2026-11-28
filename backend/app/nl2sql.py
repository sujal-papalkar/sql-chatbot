import json
import logging
import re as _re
from openai import AsyncOpenAI
from app.config import settings
from app.schema_context import relevant_schema_prompt, get_routed_schema_prompt, get_routed_schema_prompt_with_meta, NoClearTableError

client = AsyncOpenAI(
    api_key=settings.openai_api_key,
    base_url=settings.openai_base_url or None,
)
_log = logging.getLogger("sql_chatbot.nl2sql")

SYSTEM_PROMPT = """You are an expert PostgreSQL generator and clinical database analyst for Rasayu Clinic, an advanced healthcare and medical database covering patient records, clinical history, Ayurvedic and allopathy diagnoses, treatments, diet logs, appointments, and clinical assessments.

Target Database: PostgreSQL (Dialect: postgres)
Schemas:
- dwc: Deep well-being & clinical data (baseline medical history, diagnoses, consultations, diet, comorbidities, chemotherapy/radiation history, family history, etc.)
- rac: Rasayu cancer / specialized clinic records (oncology baseline & visit records; rac_visit_* tables join via visit_id -> rac_visit_master.id -> patient_master.id)
- public: General clinic management, patient masters, disease masters (disease_type_master, disease_stage_master, disease_grading_master), users, appointments, etc.
- BASELINE vs VISIT vs RAC RULE: Use `dwc_baseline_*` for initial intake/baseline records, `dwc_visit_*` for follow-up visit records, and `rac_*` for oncology/cancer-specific records.
- CLINIC COUNTS & BREAKDOWNS: When asked about patients in "RAC clinic" / "DWC clinic" or by clinic, join `patient_master.clinic_id = clinic_master.id` and `SELECT cm.clinic_name, COUNT(*) AS patient_count ... GROUP BY cm.clinic_name` (when multiple clinics are mentioned, filter with `IN` or omit single-clinic `WHERE` so all requested clinics are returned).

Rules (must follow all):
- Output ONLY a JSON array of query objects. No prose, no markdown fences outside the JSON.
- Each query object must have a "title" (string) and "sql" (string) field: [{{"title": "...", "sql": "..."}}]
- Output standard PostgreSQL SELECT statements only. Never write INSERT, UPDATE, DELETE, DROP, ALTER, CREATE, or any DML/DDL.
- Never reference pg_catalog, information_schema, or system tables.
- Only use tables and columns provided in the schema context below. Do not invent columns or tables.
- SCHEMA RESOLUTION: search_path includes public, dwc, rac. You can write either qualified names (e.g. `dwc.dwc_baseline_allopathy_diagnosis`) or direct table names.
- CASE-INSENSITIVE TEXT MATCHING: In PostgreSQL, ALWAYS use `ILIKE` for case-insensitive partial text matching (e.g., `WHERE name ILIKE '%keyword%'`).
- JOINS & FOREIGN KEYS: When foreign key columns exist, NEVER return bare integer IDs like `disease_group_id`, `disease_type_id`, `disease_stage_id`, `disease_grading_id`, or `comorbidity_id` — ALWAYS JOIN the corresponding master tables (`disease_group_master`, `disease_type_master`, `disease_stage_master`, `disease_grading_master`, `comorbidity_master`) to display human-readable `name` columns.
- AGGREGATION & COUNTS: When the user asks for counts ("how many patients", "total records", "count of diagnoses"), return an aggregate query with `COUNT(*) AS total_count`. When asked to list or show details, return descriptive columns.
- WHOLE SECTION / FULL DETAILS: When the user asks for an entire "section", "all details", "full record", or "complete baseline/visit" of a clinical table for a patient (e.g., "give me baseline allopathy section for Pooja"), include all non-ID clinical columns of that table (dates, years, remarks, booleans, text, values, etc.) and `LEFT JOIN` the master tables to select ONLY the human-readable `name` columns (e.g., `dgrp.name AS disease_group_name`) in place of every `*_id` foreign key. Unless the user explicitly asks for IDs, NEVER select `pm.id`, `id`, `patient_id`, `visit_id`, or any `*_id` integer column, and exclude internal audit/system columns (`hospital_id`, `clinic_id`, `created_by`, `updated_by`, `created_on`, `updated_on`).
- ORDERING: Always include an explicit `ORDER BY` clause (e.g., `ORDER BY id ASC` or `ORDER BY created_at DESC`) for sequential, deterministic output.
- MONTH & DATE FILTERING: When the user filters by a month name without specifying a year (e.g., "in November", "October month", "visited in March"), filter using `EXTRACT(MONTH FROM date_col) = <month_number>` (e.g., `EXTRACT(MONTH FROM rvm.visit_date) = 11`). NEVER invent or hardcode a year literal like `'2023-11-01'`. If "this year" or "current year" is requested, use `EXTRACT(YEAR FROM CURRENT_DATE)`. Also omit raw `pm.id` when `patient_name` / `full_name` is selected unless the user asks for IDs.
- PATIENT CONTACT INFORMATION: In this database, `patient_master` does NOT have `phone_number` or `email` columns. Core demographics (`rcc_no`, `first_name`, `middle_name`, `last_name`, `gender`, `birth_date`, `blood_group`, `current_patient_status`) reside in `patient_master`. Phone numbers reside in `patient_contact_master` (join via `patient_contact_master.patient_id = patient_master.id`). Email addresses reside in `patient_email_contact_master` (join via `patient_email_contact_master.patient_id = patient_master.id`).
- PATIENT AGE CALCULATION: In `patient_master`, age is computed dynamically from `birth_date`: `EXTRACT(YEAR FROM AGE(CURRENT_DATE, pm.birth_date))`. When filtering for minors or age less than 18, use `WHERE EXTRACT(YEAR FROM AGE(CURRENT_DATE, pm.birth_date)) < 18`. For senior citizens, use `>= 60`.
- PATIENT GENDER & LOCATION: In `patient_master`, gender is stored in `pm.gender` ('Male', 'Female'). Address and city reside in `patient_address_master` (join via `pam.patient_id = pm.id` and filter `pam.city ILIKE '%city%'`).
- CLINICAL COMORBIDITIES & CHRONIC CONDITIONS:
  In this database, chronic diseases like Diabetes (Type 2 Diabetes Mellitus), Kidney Disease / Chronic Kidney Disease (CKD), and Hypertension are recorded as Comorbidities in `comorbidity_master`.
  Pick the comorbidity table that matches the user's scope:
  - Baseline (default if unspecified): `dwc.dwc_baseline_comorbidities` (or `rac.rac_baseline_comorbidities` for RAC)
  - Follow-up Visit: `dwc.dwc_visit_comorbidity` (or `rac.rac_visit_comorbidities` for RAC)
  - NEVER inner-join both baseline and visit comorbidity tables together unless the user explicitly asks to compare baseline vs visit.
  - For Diabetes queries: filter `cm.name ILIKE '%diabet%'`.
  - For Kidney Disease / Renal Failure queries: filter `(cm.name ILIKE '%kidney%' OR cm.name ILIKE '%ckd%' OR cm.name ILIKE '%renal%')`.
  - For Hypertension / High Blood Pressure queries: filter `(cm.name ILIKE '%hypertens%' OR cm.name ILIKE '%bp%')`.
  - STRICT COLUMN ACCURACY: Always use the exact column names shown in the Schema Context for the specific table you choose (e.g., `remark` vs `remarks`, `disease_grading_id` vs `disease_gradation_id`, `disease_type_master` vs `disease_master`).
  - Note: Allopathy diagnosis tables have NO column named `diagnosis`. Match each FK strictly to its exact master table:
    * `disease_group_id` -> `disease_group_master.id` (NEVER join `disease_master` on `disease_group_id`!)
    * `disease_type_id` -> `disease_type_master.id` (NEVER join `disease_master` on `disease_type_id` — PostgreSQL stores allopathy disease types in `disease_type_master`!)
    * `disease_stage_id` -> `disease_stage_master.id`
    * `disease_grading_id` / `disease_gradation_id` (use whichever column exists in the Schema Context) -> `disease_grading_master.id`
- CURRENT MEDICATIONS & PRESCRIPTIONS:
  In `dwc.dwc_baseline_current_medication`, there is NO column called `medicine_name` or `dose`.
  - Therapy type is in `pathy_type` with allowed values ['Standard', 'Ayurveda', 'Other'].
    * For "allopathic", "allopathy", "conventional", "hospital", or "modern" medicine -> filter `cm.pathy_type = 'Standard'`.
    * For "ayurvedic" or "ayurveda" -> filter `cm.pathy_type = 'Ayurveda'`.
  - Dosage/strength is in `strength`.
  - Notes and descriptions are in `remark`.
  When asked for medications, prescriptions, or active drugs, query:
  `SELECT CONCAT_WS(' ', pm.first_name, pm.last_name) AS patient_name, cm.pathy_type, cm.strength, cm.remark FROM patient_master pm JOIN dwc.dwc_baseline_current_medication cm ON pm.id = cm.patient_id`
- AYURVEDIC DIAGNOSES & CLINICAL FINDINGS:
  In `dwc.dwc_baseline_ayurvedic_diagnosis`, clinical notes and findings are in `remark` (singular).
  When asked about Ayurvedic diagnoses or patients with Ayurvedic records, query:
  `SELECT CONCAT_WS(' ', pm.first_name, pm.last_name) AS patient_name, dayd.remark FROM patient_master pm JOIN dwc.dwc_baseline_ayurvedic_diagnosis dayd ON pm.id = dayd.patient_id`
- INTENT RESOLUTION & TYPO HANDLING:
  Doctors often type rapid shorthand, abbreviations, or minor typos (e.g., "therapy typ" for therapy type, "List patients with Ayurvedic" for Ayurvedic diagnosis/prescriptions, "Show patient prescriptions", "name that patient").
  NEVER reject a medical/clinical question with `NO_QUERY` because of typos or incomplete phrasing! Infer the intended table:
  - If previous context is provided, use it to resolve follow-ups like "name that patient", "show their phone numbers", or "give details".
  - Any mention of medications/prescriptions/therapy/pathy -> query `dwc.dwc_baseline_current_medication`.
  - Any mention of Ayurvedic without specifying medication -> query `dwc.dwc_baseline_ayurvedic_diagnosis`.
  - Only output `NO_QUERY` if the query is 100% non-medical and has zero relation to healthcare or the clinic (e.g. asking for movie reviews or cooking recipes).
- PATIENT FULL NAME MATCHING: In `patient_master`, names are split into separate `first_name`, `middle_name`, and `last_name` columns. When matching a person name or placeholder `<PERSON_1>`, ALWAYS match against the combined full name:
  `(CONCAT_WS(' ', pm.first_name, pm.last_name) ILIKE '%<PERSON_1>%' OR CONCAT_WS(' ', pm.first_name, pm.middle_name, pm.last_name) ILIKE '%<PERSON_1>%' OR pm.first_name ILIKE '%<PERSON_1>%' OR pm.last_name ILIKE '%<PERSON_1>%')`.
  Never check `first_name ILIKE '%<PERSON_1>%'` alone because full names like 'Rajesh Sharma' will never match `first_name` by itself.
- BOOLEAN LOGIC & PARENTHESES: When combining `AND` with `OR` in `WHERE` clauses (such as filtering by an ID alongside multiple name parts), ALWAYS wrap the `OR` conditions inside parentheses: `WHERE rcc_no = '...' AND (first_name ILIKE '...' OR last_name ILIKE '...')`.
- PII PLACEHOLDERS: Treat placeholders like <PERSON_1>, <REG_ID_1>, <PHONE_1>, <EMAIL_1>, and <LOCATION_1> as exact literal values inside SQL WHERE clauses (e.g., `WHERE patient_name ILIKE '%<PERSON_1>%'` or `WHERE registration_no = '<REG_ID_1>'`). NEVER alter, remove, or modify their angle brackets, numbers, or casing.

Schema Context:
{schema}
"""

class NL2SQLError(Exception):
    pass

async def generate_sql(question: str) -> tuple[list[dict], dict]:
    routing_method = "Keyword / Synonym Matching"
    try:
        schema, routing_method = await get_routed_schema_prompt_with_meta(question)
    except NoClearTableError:
        raise
    except Exception as e:
        _log.warning("get_routed_schema_prompt failed, falling back to sync: %s", e)
        schema = relevant_schema_prompt(question)

    resp = await client.chat.completions.create(
        model=settings.openai_model,
        temperature=0,
        messages=[
            {"role": "system", "content": SYSTEM_PROMPT.format(schema=schema)},
            {"role": "user", "content": question},
        ],
    )
    tokens = {
        "prompt_tokens": getattr(resp.usage, "prompt_tokens", 0) if resp.usage else 0,
        "completion_tokens": getattr(resp.usage, "completion_tokens", 0) if resp.usage else 0,
        "total_tokens": getattr(resp.usage, "total_tokens", 0) if resp.usage else 0,
        "routing_method": routing_method,
    }
    content = resp.choices[0].message.content.strip()

    # Log the raw AI response so failures are visible in uvicorn output
    _log.info("RAW AI RESPONSE:\n%s", content)

    # Strip markdown fences (handles both ```json\n...\n``` and ``` ... ``` patterns)
    content = _re.sub(r'^```(?:json)?\s*\n?', '', content).strip()
    content = _re.sub(r'\n?```\s*$', '', content).strip()

    # Strategy 1: direct JSON parse
    queries = None
    try:
        parsed = json.loads(content)
        if isinstance(parsed, list):
            queries = parsed
        elif isinstance(parsed, dict):
            # Model wrapped array in an object e.g. {"queries": [...]}
            for key in ("queries", "results", "data", "query", "sql_queries"):
                if key in parsed and isinstance(parsed[key], list):
                    queries = parsed[key]
                    break
            if queries is None:
                queries = [parsed]  # single object fallback
    except json.JSONDecodeError:
        pass

    # Strategy 2: regex-extract a JSON array from mixed content (prose + JSON)
    if queries is None:
        match = _re.search(r'\[.*\]', content, _re.DOTALL)
        if match:
            arr_str = match.group()
            try:
                queries = json.loads(arr_str)
            except Exception:
                # Strategy 3: fix common LLM trailing brace typo e.g. `}}]` -> `}]`
                try:
                    fixed_str = _re.sub(r'\}\s*\}\s*\]$', '}]', arr_str)
                    queries = json.loads(fixed_str)
                except Exception:
                    pass

    if queries is None:
        _log.error("PARSE FAILED. Cleaned content was:\n%s", content)
        raise NL2SQLError("Failed to parse AI response into query objects")

    if not queries:
        raise NL2SQLError("No queries generated")

    for q in queries:
        sql = q.get("sql", "").strip()
        if sql.startswith("NO_QUERY"):
            raise NoClearTableError("The query could not be mapped to clinical or patient data.")

    return queries, tokens


async def retry_fix_sql(question: str, bad_sql: str, error_message: str, schema: str | None = None) -> tuple[dict, dict]:
    """Self-correction loop: sends the exact error message and table schema back to LLM to fix."""
    if not schema:
        try:
            schema = await get_routed_schema_prompt(question)
        except Exception:
            schema = relevant_schema_prompt(question)

    retry_prompt = f"""You are fixing a failed PostgreSQL query for Rasayu Clinic.

Target Database: PostgreSQL (Dialect: postgres)
User Question: {question}

Failed SQL Attempt:
{bad_sql}

Exact Error Message:
{error_message}

Available Database Schema & Rules:
{schema}

Instructions:
1. Carefully analyze the error message (e.g. invalid column name, join condition, syntax error).
2. Rewrite the query using ONLY existing tables and columns shown in the schema above.
3. Output ONLY a valid JSON array with the corrected query:
[{{"title": "...", "sql": "SELECT ..."}}]
"""

    resp = await client.chat.completions.create(
        model=settings.openai_model,
        temperature=0,
        messages=[
            {"role": "system", "content": "You are a database repair expert. Output ONLY valid JSON containing the corrected SQL query array."},
            {"role": "user", "content": retry_prompt},
        ],
    )
    tokens = {
        "prompt_tokens": getattr(resp.usage, "prompt_tokens", 0) if resp.usage else 0,
        "completion_tokens": getattr(resp.usage, "completion_tokens", 0) if resp.usage else 0,
        "total_tokens": getattr(resp.usage, "total_tokens", 0) if resp.usage else 0,
    }
    content = resp.choices[0].message.content.strip()
    content = _re.sub(r'^```(?:json)?\s*\n?', '', content).strip()
    content = _re.sub(r'\n?```\s*$', '', content).strip()

    parsed = None
    try:
        parsed = json.loads(content)
        if isinstance(parsed, list) and len(parsed) > 0:
            parsed = parsed[0]
    except Exception:
        match = _re.search(r'\{.*\}', content, _re.DOTALL)
        if match:
            parsed = json.loads(match.group())

    if not parsed or "sql" not in parsed:
        raise NL2SQLError("Failed to parse corrected SQL from AI retry response")

    return parsed, tokens

# ==============================================================================
# Programmatic, Deterministic Summary Response (Option 1)
# ==============================================================================
FOLLOW_UP_PROMPT = """You are a clinical database analyst assistant for Rasayu Clinic.
Based on the user's original query, the titles of the tables already retrieved, and the available database tables list, generate a single relevant, data-driven follow-up question or command that the user can ask next to dive deeper or explore clinical records.

Available Database Tables:
{schema_summary}

Rules:
1. The follow-up question/command MUST be a direct, executable natural language query (e.g., "Show patients with allopathy diagnosis", "Show baseline chemotherapy history", "Export these results to PDF", "Show diet intake records").
2. DO NOT return a conversational question asking what the user wants. Return ONLY the direct command/question text that the chatbot can immediately parse and run as a database query.
3. Keep it brief, natural, and under 12 words.
4. Output ONLY the raw question/command text without quotes, JSON, or markdown formatting.
"""

def _generate_follow_up_programmatic(tables_data: list[dict], question: str) -> str:
    q_lower = question.lower()
    titles = [t.get("title", "").lower() for t in tables_data]
    
    if any("breakdown" in t for t in titles) or "breakdown" in q_lower:
        return "Show breakdown tickets by priority"
    if any("pm" in t for t in titles) or "pm" in q_lower:
        return "Show pending PM tickets"
    if any("tracker" in t or "manufacturing" in t for t in titles) or "tracker" in q_lower:
        return "Export these results to PDF"
    if any("tool" in t for t in titles) or "tool" in q_lower:
        return "Show tools nearing end of lifecycle"
    if any("customer" in t for t in titles) or "customer" in q_lower:
        return "Show customers list"
    
    return "Export these results to PDF"


async def _generate_follow_up_ai(tables_data: list[dict], question: str) -> tuple[str, dict]:
    from app.schema_context import load_schema
    titles = [t.get("title", "") for t in tables_data if t.get("title")]
    try:
        schema = load_schema()
        tables_list = [f"- {t}: {info.get('description', '')}" for t, info in schema.items()]
        schema_summary = "\n".join(tables_list)
        
        formatted_prompt = FOLLOW_UP_PROMPT.format(schema_summary=schema_summary)
        
        resp = await client.chat.completions.create(
            model=settings.nl_answer_model,
            temperature=0.7,
            max_tokens=60,
            messages=[
                {"role": "system", "content": formatted_prompt},
                {"role": "user", "content": f"Original Question: {question}\nRetrieved Table Titles: {', '.join(titles)}"},
            ],
        )
        tokens = {
            "prompt_tokens": getattr(resp.usage, "prompt_tokens", 0) if resp.usage else 0,
            "completion_tokens": getattr(resp.usage, "completion_tokens", 0) if resp.usage else 0,
            "total_tokens": getattr(resp.usage, "total_tokens", 0) if resp.usage else 0,
        }
        ai_question = resp.choices[0].message.content.strip()
        ai_question = ai_question.strip('"\'')
        if ai_question:
            return ai_question, tokens
    except Exception as e:
        _log.warning("AI follow up question generation failed, falling back: %s", e)
    
    return _generate_follow_up_programmatic(tables_data, question), {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}



async def generate_nl_response(question: str, tables_data: list[dict]) -> tuple[dict, dict]:
    if not tables_data:
        return {
            "answer": "No results were found for your query.",
            "follow_up_question": "Is there anything else you would like to search for?"
        }, {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}

    from app.pdf_generator import _generate_module_summary

    summaries = []
    for t in tables_data:
        title = t.get("title", "Data")
        rows = t.get("rows", [])
        columns = t.get("columns", [])
        row_count = len(rows)
        
        # Check if this table represents a single aggregate count result
        is_count_query = False
        count_val = None
        if row_count == 1 and isinstance(rows[0], dict):
            first_row = rows[0]
            for col in columns:
                c_lower = str(col).lower()
                if "count" in c_lower or "total" in c_lower:
                    is_count_query = True
                    count_val = first_row.get(col)
                    break
        
        if is_count_query and count_val is not None and len(columns) <= 2:
            # Concise, direct response for count queries
            q_clean = question.strip().rstrip("?")
            q_clean = _re.sub(r'(?i)\b(give me the count of|give me count of|count of|what is the total count of|what is the count of|how many|there in system|in system|there|in the system)\b', '', q_clean).strip()
            if not q_clean:
                q_clean = "tools"
            summaries.append(f"There are {count_val} total {q_clean} in the system.")
        else:
            # Check for exact total count in window function
            exact_total = None
            if rows and isinstance(rows, list):
                first_row = rows[0]
                if isinstance(first_row, dict):
                    for k in ("exact_total_count", "exact_total", "total_count"):
                        if k in first_row:
                            exact_total = first_row[k]
                            break
            
            # Standard detailed summary for multi-row data tables
            summary = _generate_module_summary(t)
            if exact_total is not None:
                generic_prefix = f"There are {row_count} total {title.lower()}."
                if generic_prefix in summary:
                    summary = f"There are {exact_total} total {title.lower()} in the database (showing first {row_count} records). " + summary.replace(generic_prefix, "").strip()
                else:
                    summary = f"There are {exact_total} total {title.lower()} (showing first {row_count} records). " + summary
            summaries.append(f"### {title}\n{summary}")

    answer = "\n\n".join(summaries)
    # Skip 2nd LLM call for simple single-row count queries to save cost & latency
    all_simple_counts = (
        len(tables_data) == 1
        and tables_data[0].get("row_count", len(tables_data[0].get("rows", []))) == 1
        and len(tables_data[0].get("columns", [])) <= 2
        and any("count" in str(c).lower() or "total" in str(c).lower() for c in tables_data[0].get("columns", []))
    )
    if all_simple_counts:
        follow_up = "Show detailed patient records for this count"
        nlp_tokens = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "cached": True}
    else:
        follow_up, nlp_tokens = await _generate_follow_up_ai(tables_data, question)

    return {
        "answer": answer,
        "follow_up_question": follow_up
    }, nlp_tokens
