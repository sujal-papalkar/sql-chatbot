import asyncio
import logging
import re
import time
import traceback
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from app.auth import CurrentUser, require_super_admin
from app.cache import sql_cache, query_cache, nl_cache
from app.config import settings
from app.db import close_pool, get_pool, run_readonly_query
# Commented out previous MCP client
# from app.mcp_client import mcp_client
from app.pdf_generator import convert_file_local
# Commented out previous NL2SQL imports
from app.nl2sql import NL2SQLError, generate_nl_response, generate_sql
# from app.nl2sql import NL2SQLError, run_hermes_agent
from app.sql_guard import SQLGuardError, validate_and_prepare
from app.token_tracker import log_token_usage
from app.pii_guard import PIITokenizer
from app.schema_context import NoClearTableError
from app.routers import files

logging.basicConfig(level=logging.INFO)
audit_logger = logging.getLogger("sql_chatbot.audit")

# ---------------------------------------------------------------------------
# Per-user last-result store & sliding-window rate limiter
# ---------------------------------------------------------------------------
_last_results_by_user: dict[str, dict] = {}
_rate_limit_buckets: dict[str, list[float]] = {}


def _check_rate_limit(user_id: str) -> None:
    limit = getattr(settings, "rate_limit_per_minute", 30)
    if limit <= 0:
        return
    now = time.time()
    bucket = [ts for ts in _rate_limit_buckets.get(user_id, []) if now - ts < 60.0]
    if len(bucket) >= limit:
        raise HTTPException(429, f"Rate limit exceeded ({limit} requests/minute). Please wait a moment.")
    bucket.append(now)
    _rate_limit_buckets[user_id] = bucket


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Pre-warm the connection pool so the first user request isn't slower.
    await get_pool()
    # Ensure database-driven synonyms table is verified in PostgreSQL
    try:
        from init_synonyms import init_synonyms_table
        await init_synonyms_table()
    except Exception as e:
        audit_logger.warning("Synonyms table verification failed: %s", e)
    # Build versioned pg_catalog snapshot once at startup (columns, PKs, FKs, views, synonyms, master terms)
    try:
        from app.snapshot import initialize_snapshot
        await initialize_snapshot()
    except Exception as e:
        audit_logger.warning("Startup schema snapshot initialization failed: %s", e)
    yield
    await close_pool()


app = FastAPI(title="SQL Chatbot Microservice", version="1.0.0", lifespan=lifespan)
app.include_router(files.router, prefix="/api/files")

# CORS — restrict origins in production via the CORS_ORIGINS env variable.
_origins = [o.strip() for o in settings.cors_origins.split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_origins,
    allow_credentials=True,
    allow_methods=["POST", "GET"],
    allow_headers=["Authorization", "Content-Type"],
)


class ChatRequest(BaseModel):
    question: str
    history: list[dict] | None = None


class TableResult(BaseModel):
    title: str
    sql: str
    columns: list[str]
    rows: list[dict]
    row_count: int

class ChatResponse(BaseModel):
    question: str
    tables: list[TableResult]
    elapsed_ms: int
    answer: str
    follow_up_question: str
    file_download_url: str | None = None
    data_as_of: str | None = None
    truncated: bool = False
    snapshot_version: str | None = None


class FeedbackRequest(BaseModel):
    question: str
    rating: str  # "up" | "down"
    comment: str | None = None
    sql: str | None = None


# ---------------------------------------------------------------------------
# Regex patterns to detect "export/create/generate" commands for files
# ---------------------------------------------------------------------------
_EXPORT_PATTERNS = [
    r'(?:^|\b)(?:export|create|generate|download|make|save|convert|get|give|show|send)\b.*\b(pdf|excel|word|xlsx|docx)\b',
    r'\bto\s+(pdf|excel|word|xlsx|docx)\b',
    r'\bas\s+(pdf|excel|word|xlsx|docx)\b',
    r'\binto\s+(pdf|excel|word|xlsx|docx)\b',
    r'\bfor\s+this\b.*\b(pdf|excel|word|xlsx|docx)\b',
    r'\b(pdf|excel|word|xlsx|docx)\b.*\bfor\s+this\b',
    r'^(?:export|create|generate|download|give|show)\s+(pdf|excel|word|xlsx|docx)',
    r'^(pdf|excel|word|xlsx|docx)\s+(?:export|create|generate|download|for|of)',
    r'(?:\s+|^)(pdf|excel|word|xlsx|docx)$',
    r'\bdownload\s+(?:pdf|report|file)\b',
    r'\bgenerate\s+(?:pdf|report)\b',
    r'^(?:yes|yep|sure|please|ok|okay|do it|generate it|create it|download it)(?:\s+(?:please|thanks|thank you))?$',
]

def _get_export_format(question: str) -> str | None:
    """Return the requested format ('pdf', 'excel', 'word') if the question is an export command."""
    q = question.strip().lower()
    for p in _EXPORT_PATTERNS:
        match = re.search(p, q, re.IGNORECASE)
        if match:
            if match.lastindex and match.group(1):
                fmt = match.group(1).lower()
                if fmt in ['excel', 'xlsx']:
                    return 'excel'
                if fmt in ['word', 'docx']:
                    return 'word'
            return 'pdf'
    return None


def _is_pure_export_command(question: str) -> bool:
    """Return True only if the question is strictly an export / download directive referring to prior results."""
    q = question.strip().lower()
    if re.match(r'^(?:yes|yep|sure|please|ok|okay|do it|generate it|create it|download it)(?:\s+(?:please|thanks|thank you))?$', q):
        return True
    if re.match(r'^(?:please\s+)?(?:export|create|generate|download|make|save|convert|get|give|show|send)?\s*(?:this|the|these|results|data|report)?\s*(?:to|as|in|into)?\s*(pdf|excel|word|xlsx|docx)(?:\s+(?:report|file|format|document|please|thanks))?$', q):
        return True
    if re.match(r'^(?:download|export|generate)\s+(?:pdf|excel|word|xlsx|docx|report|file)$', q):
        return True
    return False


def _is_count_result(tables: list) -> bool:
    """Return True if tables contain only summary count aggregates."""
    if not tables:
        return False
    if len(tables) == 1:
        t = tables[0]
        if t.get("row_count") == 1:
            cols = [str(c).lower() for c in t.get("columns", [])]
            if any("count" in c or "total" in c for c in cols) and len(cols) <= 3:
                return True
    return False


@app.get("/health")
async def health():
    from app.snapshot import get_snapshot
    from app.token_tracker import get_system_metrics
    snap = get_snapshot()
    return {
        "status": "ok",
        "env": settings.app_env,
        "snapshot_version": snap.version if snap else None,
        "tables_loaded": len(snap.domains) if snap else 0,
        "metrics": get_system_metrics(),
    }


@app.post("/api/schema/refresh")
async def refresh_schema_endpoint(user: CurrentUser = Depends(require_super_admin)):
    """Refreshes PostgreSQL schema metadata, startup snapshot, and database synonyms."""
    from init_synonyms import init_synonyms_table
    from app.snapshot import refresh_snapshot_if_needed
    await init_synonyms_table()
    snap = await refresh_snapshot_if_needed()
    return {
        "status": "success",
        "version": snap.version,
        "tables": len(snap.domains),
        "message": "Database synonyms and schema snapshot refreshed from PostgreSQL",
    }


@app.get("/api/monitoring/metrics")
async def monitoring_metrics_endpoint(user: CurrentUser = Depends(require_super_admin)):
    """Returns runtime execution metrics, latency averages, and error counters."""
    from app.token_tracker import get_system_metrics
    return get_system_metrics()


async def resolve_patients_before_sql(pii: PIITokenizer, safe_question: str) -> tuple[str | None, str | None]:
    """
    Resolves <PERSON_n> and <REG_ID_n> placeholders present in the CURRENT safe_question
    against patient_master (is_active = TRUE) before SQL generation.
    """
    import difflib
    targets = [
        (tok, val)
        for tok, val in pii.token_to_val.items()
        if tok in safe_question and (tok.startswith("<PERSON_") or tok.startswith("<REG_ID_"))
    ]
    if not targets:
        return None, None

    # Skip disambiguation if the user explicitly asks about multiple patients ("patients named ...")
    if re.search(r"\bpatients\s+named\b", safe_question, re.IGNORECASE):
        return None, None

    pool = await get_pool()
    resolved_items: list[str] = []
    async with pool.acquire() as conn:
        for tok, raw_val in targets:
            val = raw_val.strip()
            if tok.startswith("<REG_ID_"):
                rows = await conn.fetch(
                    """
                    SELECT pm.id, pm.rcc_no, CONCAT_WS(' ', pm.first_name, pm.middle_name, pm.last_name) AS full_name,
                           COALESCE(pam.city, '') AS city
                    FROM public.patient_master pm
                    LEFT JOIN public.patient_address_master pam ON pam.patient_id = pm.id AND pam.is_primary = TRUE
                    WHERE pm.is_active = TRUE AND pm.rcc_no ILIKE $1
                    ORDER BY pm.id;
                    """,
                    val,
                )
            else:
                pat = f"%{val}%"
                rows = await conn.fetch(
                    """
                    SELECT DISTINCT pm.id, pm.rcc_no, CONCAT_WS(' ', pm.first_name, pm.middle_name, pm.last_name) AS full_name,
                           COALESCE(pam.city, '') AS city
                    FROM public.patient_master pm
                    LEFT JOIN public.patient_address_master pam ON pam.patient_id = pm.id AND pam.is_primary = TRUE
                    WHERE pm.is_active = TRUE
                      AND (
                        CONCAT_WS(' ', pm.first_name, pm.last_name) ILIKE $1
                        OR CONCAT_WS(' ', pm.first_name, pm.middle_name, pm.last_name) ILIKE $1
                        OR pm.first_name ILIKE $1
                        OR pm.last_name ILIKE $1
                      )
                    ORDER BY pm.id;
                    """,
                    pat,
                )

            if len(rows) == 0:
                all_pts = await conn.fetch(
                    "SELECT rcc_no, CONCAT_WS(' ', first_name, last_name) AS full_name FROM public.patient_master WHERE is_active = TRUE;"
                )
                name_map = {r["full_name"].lower(): f"{r['full_name']} ({r['rcc_no']})" for r in all_pts if r["full_name"]}
                close = difflib.get_close_matches(val.lower(), list(name_map.keys()), n=3, cutoff=0.45)
                if close:
                    opts = ", ".join(name_map[c] for c in close)
                    return f"No active patient matched that name. Did you mean: {opts}?", None
                return "No active patient matched that name or registration number. Please check the spelling or provide the RCC number.", None

            if len(rows) > 1:
                opts = "\n".join(
                    f"- {r['rcc_no']}: {r['full_name']}" + (f" ({r['city']})" if r["city"] else "")
                    for r in rows[:8]
                )
                return f"Multiple active patients match. Which patient do you mean?\n{opts}", None

            r = rows[0]
            resolved_items.append(f"{r['rcc_no']} (id={r['id']})")

    if resolved_items:
        return None, "RESOLVED PATIENTS: " + ", ".join(resolved_items)
    return None, None


@app.post("/chat/query", response_model=ChatResponse)
async def chat_query(req: ChatRequest, user: CurrentUser = Depends(require_super_admin)):
    _check_rate_limit(str(user.user_id))
    start = time.perf_counter()

    # ------------------------------------------------------------------
    # Place 1: Inbound User Prompt PII Tokenization
    # Fresh in-memory vault per request ensures isolation across sessions
    # ------------------------------------------------------------------
    pii = PIITokenizer()
    safe_question = pii.tokenize_text(req.question)

    # ------------------------------------------------------------------
    # 1. Check if this is a pure file export command (e.g. "export to pdf")
    #    If so, use the last query results directly — no need to re-query.
    # ------------------------------------------------------------------
    requested_format = _get_export_format(safe_question)
    is_pure_export = _is_pure_export_command(safe_question)
    
    sql_tokens = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    nlp_tokens = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}

    user_key = str(user.user_id)
    user_last_results = _last_results_by_user.setdefault(user_key, {"question": "", "tables": [], "timestamp": 0})

    if requested_format and is_pure_export:
        if not user_last_results["tables"]:
            return ChatResponse(
                question=req.question,
                tables=[],
                elapsed_ms=int((time.perf_counter() - start) * 1000),
                answer="I don't have any data to export right now. Please ask me a question to get some data first (e.g., 'show me tools nearing end of lifecycle'), and then I can export it for you.",
                follow_up_question="What data would you like to see?",
                file_download_url=None,
            )

        export_tables = user_last_results["tables"]

        # If previous query was a COUNT summary, fetch full detailed records for PDF export
        if _is_count_result(export_tables) and user_last_results["question"]:
            detail_q = re.sub(r'(?i)\b(give me the count of|give me count of|count of|how many|total count of|what is the count of)\b', 'list all details of', user_last_results["question"]).strip()
            if not detail_q or detail_q == user_last_results["question"]:
                detail_q = f"show complete detailed list of {user_last_results['question']}"
            
            try:
                cached_detail = sql_cache.get(detail_q)
                if cached_detail is not None:
                    queries = cached_detail[0] if isinstance(cached_detail, tuple) else cached_detail
                    sql_tokens = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "cached": True}
                else:
                    queries, raw_tokens = await generate_sql(detail_q)
                    sql_tokens = raw_tokens
                    sql_cache.set(detail_q, (queries, raw_tokens))

                if queries:
                    export_tables = queries
                    user_last_results["tables"] = queries
            except Exception as e:
                audit_logger.warning("Failed to fetch detailed records for export: %s", e)

        audit_logger.info(
            "%s export shortcut: using %d tables for export",
            requested_format.upper(), len(export_tables),
        )
        
        try:
            file_result = await convert_file_local(export_tables, requested_format)
            file_uuid = file_result["file_uuid"]
            doc_name = file_result["document_name"]
            extension = file_result["extension"]
            file_download_url = f"http://localhost:8000/api/files/download/{file_uuid}.{extension}?name={doc_name}"
            
            elapsed_ms = int((time.perf_counter() - start) * 1000)
            ans_text = f"The requested report has been compiled into a {requested_format.title()} file for you. Document: {doc_name}"
            
            total_recs = sum(t.get("row_count", 0) for t in export_tables)
            log_token_usage(
                question=safe_question,
                answer=ans_text,
                sql_tokens=sql_tokens,
                nlp_tokens=nlp_tokens,
                total_records=total_recs,
                is_large_data=total_recs > 100,
                sql_model=settings.openai_model,
                nlp_model=settings.nl_answer_model,
                routing_method="File Export",
            )

            return ChatResponse(
                question=req.question,
                tables=[],
                elapsed_ms=elapsed_ms,
                answer=ans_text,
                follow_up_question="Is there anything else you would like to know?",
                file_download_url=file_download_url,
            )
        except Exception as e:
            audit_logger.error("File conversion failed: %s", e)
            raise HTTPException(500, f"File generation failed: {e}")

    # ------------------------------------------------------------------
    # 2. NL2SQL Generation Pipeline with PII Guard & Multi-Turn History
    # ------------------------------------------------------------------
    sql_question = re.sub(r'(?i)\b(in|to|as|into|for)\s+(pdf|excel|word|xlsx|docx)\b', '', safe_question)
    sql_question = re.sub(r'(?i)\b(pdf|excel|word|xlsx|docx)\b', '', sql_question).strip()
    if not sql_question:
        sql_question = safe_question

    # Contextualize Follow-up Questions when the current question has pronouns/follow-up cues,
    # or is a short reply to a prior bot clarification (prevents unrelated topic bleed across turns).
    context_prefix = ""
    _last_bot_text = ""
    if req.history:
        for h in reversed(req.history):
            if str(h.get("sender", "")).strip().lower() in ("bot", "assistant", "ai") and h.get("text"):
                _last_bot_text = str(h.get("text", "")).strip()
                break
    _bot_asked_clarification = bool(
        _last_bot_text and re.search(r'(\?|which patient|did you mean|please specify|clarify)', _last_bot_text, re.IGNORECASE)
    )
    _has_pronoun_ref = bool(re.search(
        r'\b(their|them|they|those|these|his|her|him|she|he|its|same|above|previous)\b'
        r'|^\s*(what about|how about|and\s+|also\s+|only\s+|filter by\s+)',
        safe_question,
        re.IGNORECASE,
    ))
    _has_pii_token = bool(re.search(r'<(?:PERSON|REG_ID|LOCATION)_\d+>', safe_question))
    _is_short_reply = (
        (_bot_asked_clarification or _has_pii_token)
        and len(safe_question.split()) <= getattr(settings, "followup_short_reply_words", 4)
        and not re.search(r'\b(how|what|which|list|show|give|count|total)\b', safe_question, re.IGNORECASE)
    )
    if req.history and (_has_pronoun_ref or _is_short_reply):
        safe_user_turns = []
        for h in req.history:
            sender = str(h.get("sender", "")).strip().lower()
            if sender in ("user", "doctor", "human") and h.get("text"):
                raw_text = str(h.get("text", "")).strip()
                if raw_text and raw_text != req.question.strip():
                    safe_user_turns.append(pii.tokenize_text(raw_text))
        if safe_user_turns:
            recent_turns = safe_user_turns[-getattr(settings, "history_turns", 2):]
            bot_ctx = ""
            if _bot_asked_clarification and _last_bot_text:
                safe_bot = pii.tokenize_text(_last_bot_text[:300]).strip()
                bot_ctx = f"\nPrevious Assistant Clarification: {safe_bot}"
            if len(recent_turns) == 1:
                context_prefix = f"Context (Previous Question): {recent_turns[0].strip()}{bot_ctx}\nFollow-up Question: "
            else:
                history_lines = "\n".join(f"- {t.strip()}" for t in recent_turns)
                context_prefix = f"Context (Previous Questions):\n{history_lines}{bot_ctx}\nFollow-up Question: "

    effective_sql_question = f"{context_prefix}{sql_question}" if context_prefix else sql_question

    # Pre-SQL patient identity resolution & disambiguation
    # If the current turn has no explicit person/reg_id token but is a pronoun/context follow-up,
    # resolve patient identity from the contextualized question so RESOLVED PATIENTS carries forward.
    _has_own_patient_tok = bool(re.search(r'<(?:PERSON|REG_ID)_\d+>', safe_question))
    _resolve_input = safe_question if (_has_own_patient_tok or not context_prefix) else effective_sql_question
    clar_msg, resolved_block = await resolve_patients_before_sql(pii, _resolve_input)
    if clar_msg:
        elapsed_ms = int((time.perf_counter() - start) * 1000)
        return ChatResponse(
            question=req.question,
            tables=[],
            elapsed_ms=elapsed_ms,
            answer=clar_msg,
            follow_up_question="Please specify the patient name or RCC number.",
            file_download_url=None,
        )
    if resolved_block:
        effective_sql_question = f"{effective_sql_question}\n{resolved_block}"

    # ==================================================================
    # MANUAL GENERATION & EXECUTION:
    # ==================================================================
    cached_queries = sql_cache.get(effective_sql_question)
    if cached_queries is not None:
        queries = cached_queries[0] if isinstance(cached_queries, tuple) else cached_queries
        sql_tokens = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "cached": True, "routing_method": "SQL Cache"}
    else:
        try:
            queries, sql_tokens = await generate_sql(effective_sql_question)
            sql_cache.set(effective_sql_question, (queries, sql_tokens))
        except (NoClearTableError, NL2SQLError) as e:
            # If the router and catalog find no clear table, or query cannot be mapped:
            # Return a normal chat message (not an error) and do not run any SQL.
            audit_logger.info("Clarification required (no clear table mapped): %s", e)
            elapsed_ms = int((time.perf_counter() - start) * 1000)
            clarification_msg = str(e) if isinstance(e, NoClearTableError) and len(str(e)) > 10 and "No clear table" not in str(e) else "Which data do you mean: patient details, conditions, or treatment?"
            log_token_usage(
                question=safe_question,
                answer=clarification_msg,
                sql_tokens=sql_tokens,
                nlp_tokens=nlp_tokens,
                total_records=0,
                is_large_data=False,
                sql_model=settings.openai_model,
                nlp_model=settings.nl_answer_model,
                routing_method="Clarification Gate",
            )
            return ChatResponse(
                question=req.question,
                tables=[],
                elapsed_ms=elapsed_ms,
                answer=clarification_msg,
                follow_up_question=clarification_msg,
                file_download_url=None,
            )

    async def _execute_single_query(q: dict):
        raw_sql_tokenized = q.get("sql", "")
        title = pii.detokenize_text(q.get("title", "Data"))
        raw_sql = pii.detokenize_sql(raw_sql_tokenized)

        # Self-correction loop: sqlglot check + DB execution retry
        max_attempts = 2
        safe_sql = raw_sql
        columns = []
        rows = []

        for attempt in range(max_attempts + 1):
            try:
                # 1. sqlglot AST and security validation
                q_counts_patients = str(q.get("counts", "patients")).lower() != "records"
                wants_inactive = bool(re.search(r'\b(inactive|deleted|historical|history|all records)\b', safe_question, re.IGNORECASE))
                safe_sql = validate_and_prepare(
                    raw_sql,
                    role=user.role,
                    max_rows=settings.export_max_rows if requested_format else settings.max_rows,
                    override_limit=True if requested_format else False,
                    count_patients=q_counts_patients,
                    enforce_is_active=not wants_inactive,
                )
            except SQLGuardError as e:
                audit_logger.warning("sqlglot AST check failed (attempt %d): %s", attempt, e)
                if attempt < max_attempts:
                    from app.nl2sql import retry_fix_sql
                    try:
                        fixed_obj, _ = await retry_fix_sql(
                            safe_question,
                            raw_sql,
                            f"sqlglot AST error: {e}",
                            schema=sql_tokens.get("schema_context"),
                        )
                        raw_sql = pii.detokenize_sql(fixed_obj.get("sql", ""))
                        continue
                    except Exception as retry_err:
                        audit_logger.warning("Retry failed: %s", retry_err)
                audit_logger.warning("REJECTED user=%s question=%r generated_sql=%r reason=%s", user.user_id, safe_question, raw_sql, e)
                raise HTTPException(400, f"Generated query failed safety checks: {e}")

            # 2. Execution in PostgreSQL
            cached_result = query_cache.get(safe_sql)
            if cached_result is not None:
                columns, rows = cached_result
                break
            else:
                try:
                    columns, rows = await run_readonly_query(safe_sql)
                    query_cache.set(safe_sql, (columns, rows))
                    break
                except TimeoutError as e:
                    raise HTTPException(504, str(e))
                except Exception as e:
                    audit_logger.warning("DB execution error (attempt %d): %s", attempt, e)
                    if attempt < max_attempts:
                        from app.nl2sql import retry_fix_sql
                        fixed_obj, _ = await retry_fix_sql(
                            safe_question,
                            safe_sql,
                            f"PostgreSQL execution error: {e}",
                            schema=sql_tokens.get("schema_context"),
                        )
                        raw_sql = pii.detokenize_sql(fixed_obj.get("sql", ""))
                        continue
                    # Evict from SQL cache so failed queries are not frozen in memory
                    sql_cache.evict(effective_sql_question)
                    raise HTTPException(500, f"Query execution failed: {e}")

        return {
            "title": title,
            "sql": safe_sql,
            "columns": columns,
            "rows": rows,
            "row_count": len(rows),
        }
    try:
        tables_results = list(await asyncio.gather(*[_execute_single_query(q) for q in queries]))
    except Exception as e:
        # Evict failing query from cache so subsequent queries don't reuse invalid SQL
        sql_cache.evict(effective_sql_question)
        raise e
    
    try:
        nl_data, nlp_tokens = await generate_nl_response(safe_question, tables_results)
        answer = pii.detokenize_text(nl_data["answer"])
        follow_up = pii.detokenize_text(nl_data["follow_up_question"])
    except Exception as e:
        audit_logger.error("Failed to generate NL response: %s", e)
        answer = "Here are the results for your query."
        follow_up = "Is there anything else you would like to know?"

    # ==================================================================
    # NEW HERMES AGENT EXECUTION FLOW (COMMENTED OUT):
    # ==================================================================
    # cached_agent_output = sql_cache.get(sql_question)
    # if cached_agent_output is not None:
    #     agent_data, sql_tokens = cached_agent_output
    #     sql_tokens = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "cached": True}
    # else:
    #     try:
    #         agent_data, sql_tokens = await run_hermes_agent(sql_question)
    #         sql_cache.set(sql_question, (agent_data, sql_tokens))
    #     except Exception as e:
    #         audit_logger.error("Hermes Agent execution failed: %s", e)
    #         raise HTTPException(422, f"Hermes Agent could not process query: {e}")
    # 
    # raw_tables = agent_data.get("tables", [])
    # tables_results = []
    # for t in raw_tables:
    #     tables_results.append({
    #         "title": t.get("title", "Data"),
    #         "sql": t.get("sql", ""),
    #         "columns": t.get("columns", []),
    #         "rows": t.get("rows", []),
    #         "row_count": t.get("row_count", len(t.get("rows", []))),
    #     })
    # 
    # answer = agent_data.get("answer", "Here are the query results.")
    # follow_up = agent_data.get("follow_up_question", "Is there anything else you would like to know?")


    # Store last results per user for future PDF/Excel export commands
    user_last_results["question"] = sql_question
    user_last_results["tables"] = tables_results
    user_last_results["timestamp"] = time.time()

    # ------------------------------------------------------------------
    # 4. Generate response (File export or NL answer)
    # ------------------------------------------------------------------
    file_download_url = None
    try:
        is_large_data = len(tables_results) >= 5 or sum(t["row_count"] for t in tables_results) > 100

        if requested_format:
            file_result = await convert_file_local(tables_results, requested_format)
            file_uuid = file_result["file_uuid"]
            doc_name = file_result["document_name"]
            extension = file_result["extension"]
            file_download_url = f"http://localhost:8000/api/files/download/{file_uuid}.{extension}?name={doc_name}"
            
            answer = f"The requested report has been compiled into an {requested_format.title()} file for you. Document: {doc_name}"
            follow_up = "Is there anything else you would like to know?"
            tables_results = []  # Clear payload to protect chat interface
        elif is_large_data:
            answer = f"The requested data is very large ({len(tables_results)} tables, {sum(t['row_count'] for t in tables_results)} total records). Rendering this directly might clutter your screen."
            follow_up = "Would you like me to generate a downloadable PDF report for this data?"
            tables_results = []  # Clear payload to protect chat interface
    except Exception as e:
        audit_logger.error("Failed to generate response or File: %s", e)
        audit_logger.error("Full traceback:\n%s", traceback.format_exc())
        answer = f"I encountered an error: {e}"
        follow_up = "Is there anything else you would like to know?"
        if is_large_data or requested_format:
            tables_results = []

    elapsed_ms = int((time.perf_counter() - start) * 1000)

    total_recs = sum(t.get("row_count", 0) for t in (tables_results or export_tables if 'export_tables' in locals() else tables_results))
    tokenized_answer_for_log = nl_data.get("answer", "") if 'nl_data' in locals() and isinstance(nl_data, dict) else "[error]"
    log_token_usage(
        question=safe_question,
        answer=tokenized_answer_for_log,
        sql_tokens=sql_tokens,
        nlp_tokens=nlp_tokens,
        total_records=total_recs,
        is_large_data=is_large_data if 'is_large_data' in locals() else (total_recs > 100),
        routing_method=sql_tokens.get("routing_method", "Keyword / Synonym Matching"),
    )

    audit_logger.info(
        "user=%s question=%r tables_count=%d elapsed_ms=%d",
        user.user_id, safe_question, len(tables_results), elapsed_ms,
    )

    from app.snapshot import get_snapshot
    snap = get_snapshot()
    max_cap = settings.export_max_rows if requested_format else settings.max_rows
    is_truncated = any(t.get("row_count", 0) >= max_cap for t in (tables_results or []))

    return ChatResponse(
        question=req.question,
        tables=tables_results,
        elapsed_ms=elapsed_ms,
        answer=answer,
        follow_up_question=follow_up,
        file_download_url=file_download_url,
        data_as_of=snap.loaded_at if snap else None,
        truncated=is_truncated,
        snapshot_version=snap.version if snap else None,
    )


@app.post("/feedback")
async def submit_feedback(req: FeedbackRequest, user: CurrentUser = Depends(require_super_admin)):
    import json as _json
    from datetime import datetime, timezone
    from pathlib import Path
    pii = PIITokenizer()
    entry = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "user_id": user.user_id,
        "rating": req.rating,
        "question_tokenized": pii.tokenize_text(req.question),
        "comment_tokenized": pii.tokenize_text(req.comment) if req.comment else None,
        "sql": req.sql,
    }
    fb_path = Path(__file__).resolve().parent.parent / "feedback_log.jsonl"
    with open(fb_path, "a", encoding="utf-8") as f:
        f.write(_json.dumps(entry) + "\n")
    return {"status": "recorded"}


@app.post("/admin/refresh-snapshot")
async def admin_refresh_snapshot(user: CurrentUser = Depends(require_super_admin)):
    from app.snapshot import refresh_snapshot_if_needed
    snap = await refresh_snapshot_if_needed()
    return {"status": "refreshed", "version": snap.version, "tables": len(snap.domains)}
