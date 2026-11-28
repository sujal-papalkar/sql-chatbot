# Rasayu Clinic - SQL Chatbot Microservice (FastAPI + OpenAI + PostgreSQL)

Natural-language analytics over the **Rasayu Clinic** PostgreSQL database (`sql_chatbot_rasayu`), supporting `admin`, `clinic_admin`, and `doctor` roles.

Answers clinical and operational questions like:
- *"How many patients are in the database?"*
- *"Show allopathy diagnosis records"*
- *"Show baseline chemotherapy history"*
- *"Show diet records for patients"*
- *"Export these results to PDF / Excel / Word"*

---

## Architecture Overview

1. **Request & Auth:** `POST /chat/query` verifies JWT signature and role (`admin`, `clinic_admin`, `doctor`).
2. **PII Masking:** `app/pii_guard.py` applies bi-directional pseudonymization to protect patient identifiers (names, phone, registration numbers).
3. **Keyword Router (Plain Python):** `app/schema_context.py` scores tables by word matches (table name = 3, synonym = 2, column = 1). Keeps tables $\ge \text{MIN\_SCORE}$ (default 3, max 8). If unsure, falls back to a compact AI catalog reader.
4. **One-Way Directional FK Expansion:** Child tables pull required parent tables (`patient_master`, `comorbidity_master`), while parent tables do not pull all children—cutting prompt tokens by 60%–80%.
5. **NL2SQL Generation:** `app/nl2sql.py` sends only the 2–4 routed schemas and verified few-shot examples to the LLM (`gpt-4o-mini` or `gemini-flash`).
6. **AST Guardrail & Self-Correction:** `app/sql_guard.py` parses SQL with `sqlglot` (`dialect="postgres"`). If AST or PostgreSQL execution fails, an automated 2-attempt retry loop (`retry_fix_sql`) repairs the SQL using exact database error feedback.
7. **Execution:** `app/db.py` executes queries asynchronously via `asyncpg` against PostgreSQL with query timeouts.
8. **Token Tracking & Audit:** Queries, tokens, and billing costs are logged in real-time to both `token_usage_details.xlsx` and the dedicated `doctor_token_usage_details.xlsx`.

---

## Setup & Running

### 1. Virtual Environment & Dependencies
```powershell
cd backend
python -m venv venv
.\venv\Scripts\Activate.ps1
pip install -r requirements.txt
playwright install chromium   # Optional: needed for PDF export
```

### 2. Configure Environment (`.env`)
Copy `.env.example` to `.env` or edit `.env`:
```env
OPENAI_API_KEY=your_openai_api_key
OPENAI_MODEL=gpt-4o-mini
NL_ANSWER_MODEL=gpt-4o-mini

DB_CONNECTION=postgres
DB_HOST=127.0.0.1
DB_PORT=5432
DB_NAME=sql_chatbot_rasayu
DB_USER=postgres
DB_PASSWORD=your_postgres_password

JWT_SECRET=rasayu-clinic-secret-key-production-2026
JWT_ALGORITHM=HS256
REQUIRED_ROLE=super_admin

ALLOWED_TABLES_FILE=context/doctor_schema_context.json
MIN_SCORE=3
```

### 3. Generate a JWT Token
```powershell
python create_token.py --role doctor --name "Dr. Sujal"
```

### 4. Run the Server
```powershell
uvicorn app.main:app --reload --port 8000
```
Open **http://localhost:8000/docs** in your browser.

---

## Re-extracting Schema
If the database schema changes, re-generate `schema_context.json`:
```powershell
python context/extract_postgres_schema.py
```
