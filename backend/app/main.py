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
# Per-user last-result store for PDF/Excel export of previous query data
# ---------------------------------------------------------------------------
_last_results_by_user: dict[str, dict] = {}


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
    return {"status": "ok"}


@app.post("/api/schema/refresh")
async def refresh_schema_endpoint(user: CurrentUser = Depends(require_super_admin)):
    """Refreshes PostgreSQL schema metadata and database synonyms."""
    from init_synonyms import init_synonyms_table
    await init_synonyms_table()
    return {"status": "success", "message": "Database synonyms and schema metadata verified from PostgreSQL"}


@app.get("/api/monitoring/metrics")
async def monitoring_metrics_endpoint(user: CurrentUser = Depends(require_super_admin)):
    """Returns runtime execution metrics, latency averages, and error counters."""
    from app.token_tracker import get_system_metrics
    return get_system_metrics()


@app.post("/chat/query", response_model=ChatResponse)
async def chat_query(req: ChatRequest, user: CurrentUser = Depends(require_super_admin)):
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

    # Contextualize Follow-up Questions with Conversation History
    # HISTORY PII: Apply the PII tokenizer to chat history before it goes to
    # the LLM, and send user messages only, not bot replies.
    context_prefix = ""
    if req.history:
        safe_user_turns = []
        for h in req.history:
            sender = str(h.get("sender", "")).strip().lower()
            # Send user messages only, not bot replies
            if sender in ("user", "doctor", "human") and h.get("text"):
                raw_text = str(h.get("text", "")).strip()
                if raw_text and raw_text != req.question.strip():
                    # Apply PII tokenizer before it goes to the LLM
                    safe_user_turns.append(pii.tokenize_text(raw_text))
        if safe_user_turns:
            recent_turns = safe_user_turns[-3:]
            if len(recent_turns) == 1:
                context_prefix = f"Context (Previous Question): {recent_turns[0].strip()}\nFollow-up Question: "
            else:
                history_lines = "\n".join(f"- {t.strip()}" for t in recent_turns)
                context_prefix = f"Context (Previous Questions):\n{history_lines}\nFollow-up Question: "

    effective_sql_question = f"{context_prefix}{sql_question}" if context_prefix else sql_question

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
            # Return a normal chat message (not an error):
            # "Which data do you mean: patient details, conditions, or treatment?"
            # Do not run any SQL.
            audit_logger.info("Clarification required (no clear table mapped): %s", e)
            elapsed_ms = int((time.perf_counter() - start) * 1000)
            clarification_msg = "Which data do you mean: patient details, conditions, or treatment?"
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
        raw_sql = pii.detokenize_text(raw_sql_tokenized)

        # Self-correction loop: sqlglot check + DB execution retry
        max_attempts = 2
        safe_sql = raw_sql
        columns = []
        rows = []

        for attempt in range(max_attempts + 1):
            try:
                # 1. sqlglot AST and security validation
                safe_sql = validate_and_prepare(
                    raw_sql,
                    role=user.role,
                    max_rows=settings.export_max_rows if requested_format else settings.max_rows,
                    override_limit=True if requested_format else False,
                )
            except SQLGuardError as e:
                audit_logger.warning("sqlglot AST check failed (attempt %d): %s", attempt, e)
                if attempt < max_attempts:
                    from app.nl2sql import retry_fix_sql
                    fixed_obj, _ = await retry_fix_sql(safe_question, raw_sql, f"sqlglot AST error: {e}")
                    raw_sql = pii.detokenize_text(fixed_obj.get("sql", ""))
                    continue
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
                        fixed_obj, _ = await retry_fix_sql(safe_question, safe_sql, f"PostgreSQL execution error: {e}")
                        raw_sql = pii.detokenize_text(fixed_obj.get("sql", ""))
                        continue
                    # Evict from SQL cache so failed queries are not frozen in memory
                    sql_cache.evict(effective_sql_question)
                    raise HTTPException(500, f"Query execution failed: {e}")

        # Update cache with the validated, working SQL query
        sql_cache.set(effective_sql_question, ([{"title": title, "sql": safe_sql}], sql_tokens))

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
        sql_cache.evict(sql_question)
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
    log_token_usage(
        question=safe_question,
        answer=answer,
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

    return ChatResponse(
        question=req.question,
        tables=tables_results,
        elapsed_ms=elapsed_ms,
        answer=answer,
        follow_up_question=follow_up,
        file_download_url=file_download_url,
    )
