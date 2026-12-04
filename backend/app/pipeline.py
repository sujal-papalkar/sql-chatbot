"""
Main NL2SQL Pipeline State Machine (Section 2).
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
import traceback
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph
from langsmith import tracing_context

from fastapi import BackgroundTasks, HTTPException
from pydantic import BaseModel, Field

from app.answer.composer import compose_answer
from app.catalog.linking import LinkingOutcome, link_spans, record_learned_confirmation
from app.catalog.models import BuiltPrompt, CatalogExample, RetrievalResult
from app.catalog.prompt_builder import build_schema_prompt
from app.catalog.requirements import Coverage, focused_sources
from app.catalog.retrieval import RetrievalRequest, _ensure_cache_loaded, context_route, ground, retrieve_schema
from app.conversation.intent import IntentContext, classify_intent, make_query_clarification, plan_independent_sections
from app.conversation.models import PendingAction, PendingOption, Turn
from app.conversation.patient_resolver import resolve_patients_before_sql
from app.conversation.repo import ConversationRepo
from app.core.auth import CurrentUser
from app.core.config import settings
from app.core.errors import BudgetExhausted, ExecutionFailed, PipelineError, QueryTimeout, RepairExhausted
from app.core.logger import configure_logging, get_request_id, request_id_scope, sanitize_for_log, set_request_id
from app.core.rate_limit import rate_limiter
from app.export.jobs import create_export_job, run_export_job_task
from app.llm.client import LLMCallMeta
from app.llm.schemas import CarriedFilters, IntentResult, PlannerOutput, SQLGenerationResult, SQLQueryItem
from app.pii.vault import PIIVaultStore
from app.sql.patient_overview import build_sections, describe_overview, is_overview_request, run_sections
from app.sql.projections import lookup_foreign_keys
from app.sql.clinical_plan import (
    DiagnosisQueryPlan,
    PatientQueryPlan,
    VisitQueryPlan,
    parse_diagnosis_plan,
    parse_patient_plan,
    parse_visit_plan,
)
from app.sql.executor import ExecutedQueryResult, covers_batch_sources, guard_repair_execute_verify, query_sources
from app.sql.generator import (
    GenerationRequest,
    generate_with_clarification_retry,
    generate_sql_structured,
    prune_schema_candidates,
    remember_validated_sql,
)

logger = logging.getLogger("sql_chatbot.pipeline")


class ChatRequest(BaseModel):
    conversation_id: uuid.UUID | None = None
    message: str = Field(min_length=1, max_length=2000)


class ChatResponse(BaseModel):
    conversation_id: uuid.UUID
    turn_id: uuid.UUID
    status: str = "ok"
    reason_code: str | None = None
    question: str
    standalone_question: str | None = None
    interpretation: str | None = None
    answer: str
    tables: list[dict[str, Any]] = Field(default_factory=list)
    suggestions: list[str] = Field(default_factory=list)
    follow_up_question: str | None = None
    elapsed_ms: int = 0
    file_job_id: uuid.UUID | None = None
    file_status: str | None = None
    warnings: list[str] = Field(default_factory=list)


async def _get_known_names(cache: Any, message: str) -> set[str]:
    from app.core.db import get_readonly_pool

    root = cache.tables.get(cache.patient_root.rsplit(".", 1)[-1].lower())
    if root is None:
        return set()
    tokens = list(dict.fromkeys(re.findall(r"[^\W\d_]{2,}", message.lower())))[:80]
    names = [column.column_name for column in root.columns if column.role == "name_part"]
    if not tokens or not names:
        return set()

    def quote(identifier: str) -> str:
        return '"' + identifier.replace('"', '""') + '"'

    source = f"{quote(root.schema_name)}.{quote(root.table_name)}"
    name_values = ", ".join(f"(lower(p.{quote(column)}))" for column in names)
    try:
        pool = await get_readonly_pool()
        async with pool.acquire() as conn:
            # Return only tokens already supplied by this user. Never load other patients' names.
            rows = await conn.fetch(
                f"SELECT DISTINCT candidate.token FROM {source} p "
                f"CROSS JOIN LATERAL (VALUES {name_values}) candidate(token) "
                "WHERE candidate.token = ANY($1::text[]);",
                tokens,
            )
        return {row["token"] for row in rows}
    except Exception as exc:
        logger.warning("Patient name masking lookup failed: %s", type(exc).__name__)
        return set()


ClinicalPlan = PatientQueryPlan | VisitQueryPlan | DiagnosisQueryPlan


async def _clinic_directory(cache: Any, question: str, state: Any):
    """Resolve clinic names only for questions that can use the typed patient route."""
    text = question.casefold()
    if not re.search(r"\b(?:in|at|across|about|for|by|per)\b", text):
        return None, set()
    if not re.search(r"\bpatients?\b", text) and not state.resolved_entities.get("patient_query_plan"):
        return None, set()
    root = cache.tables.get(cache.patient_root)
    if root is None:
        return None, set()
    clinic_columns = {column.column_name for column in root.columns if column.role == "clinic_ref"}
    relationships = [
        fk for fk in cache.fks if fk.src_table == root.table_name and fk.src_column in clinic_columns
        and (lookup := cache.tables.get(fk.dst_table)) is not None and lookup.kind in {"lookup", "master"}
    ]
    if len(relationships) != 1:
        return None, set()
    relation = relationships[0]
    lookup = cache.tables[relation.dst_table]
    if not any(column.column_name == relation.dst_column and column.is_pk for column in lookup.columns):
        return None, set()
    labels = [c.column_name for c in lookup.columns if c.role == "label" and not c.is_sensitive and "name" in c.column_name]
    if len(labels) != 1:
        return None, set()
    name = labels[0]
    if not all(re.fullmatch(r"[a-z_][a-z0-9_]*", ident) for ident in (lookup.schema_name, lookup.table_name, name)):
        return None, set()
    from app.core.db import run_readonly_query
    active = " AND is_active IS TRUE" if lookup.is_active_col else ""
    try:
        _, rows = await run_readonly_query(
            f'SELECT DISTINCT LOWER("{name}") AS scope_label FROM "{lookup.schema_name}"."{lookup.table_name}" WHERE "{name}" IS NOT NULL{active} LIMIT 101',
            check_explain=False,
        )
    except Exception:
        return None, set()
    if len(rows) >= 101:
        return None, set()
    return (lookup, relation, name), {str(row["scope_label"]).strip() for row in rows}


def _select_clinical_plan(state: Any, cache: Any, question: str, clinic_source=None, clinic_names=None) -> tuple[ClinicalPlan | None, SQLQueryItem | None]:
    # Use the last successful result as context for supported follow-ups.
    previous = state.resolved_entities.get("patient_query_plan")
    previous_patient = PatientQueryPlan.model_validate(previous) if previous else None
    previous = state.resolved_entities.get("visit_query_plan")
    previous_visit = VisitQueryPlan.model_validate(previous) if previous else None
    pending = state.pending_action
    awaiting_choice = pending and pending.type != "offer_export" and pending.expires_at > datetime.now(timezone.utc)
    plan = None
    if not awaiting_choice:
        plan = (
            parse_patient_plan(question, previous_patient, clinic_names=clinic_names)
            or parse_visit_plan(question, previous_visit)
            or parse_diagnosis_plan(question)
        )
    source = cache.tables.get(plan.table_name) if plan else None
    if source is None or plan is None:
        return plan, None
    from app.catalog.retrieval import get_scoped_tables

    scoped = get_scoped_tables(cache)
    if scoped is not None and plan.table_name not in scoped:
        # Typed plans must stay inside the configured catalog scope; use the general route instead.
        return None, None
    if isinstance(plan, (VisitQueryPlan, DiagnosisQueryPlan)):
        return plan, plan.compile(source, bind_values=True)
    item = plan.compile(source, clinic_source)
    return plan, item


async def run_chat_pipeline(
    *,
    req: ChatRequest,
    user: CurrentUser,
    background_tasks: BackgroundTasks | None = None,
) -> ChatResponse:
    configure_logging()
    with request_id_scope():
        return await _run_chat_pipeline_with_request_id(req=req, user=user, background_tasks=background_tasks)


async def _run_chat_pipeline_with_request_id(
    *,
    req: ChatRequest,
    user: CurrentUser,
    background_tasks: BackgroundTasks | None = None,
) -> ChatResponse:
    t_start = time.perf_counter()
    rate_limiter.check(user.user_id)
    repo = ConversationRepo()
    vault = PIIVaultStore()
    state = None
    pii = None
    safe_message = "(question unavailable)"
    snapshot_ver = ""
    user_turn_id = uuid.uuid4()
    asst_turn_id = uuid.uuid4()

    class TurnWorkflowState(TypedDict, total=False):
        response: ChatResponse
        stage: str
        plan: ClinicalPlan | None
        item: SQLQueryItem | None
        interpreted: IntentContext
        intent_ms: int

    async def load_context(_: TurnWorkflowState) -> TurnWorkflowState:
        nonlocal state, snapshot_ver, cache
        state = await repo.get_or_create_conversation(
            conversation_id=req.conversation_id,
            user_id=user.user_id,
            role=user.role,
            title="Clinical query",
            allowed_clinic_ids=user.allowed_clinic_ids,
        )
        cache = await _ensure_cache_loaded()
        snapshot_ver = cache.version or "unbuilt"
        return {"stage": "context_loaded"}

    async def protect_question(_: TurnWorkflowState) -> TurnWorkflowState:
        nonlocal pii, safe_message
        known_names = await _get_known_names(cache, req.message)
        pii = await vault.load_tokenizer(
            state.id, known_names=known_names, extra_non_name_words=set(cache.synonyms),
        )
        safe_message = pii.tokenize_text(req.message)
        return {"stage": "question_protected"}

    async def route_question(_: TurnWorkflowState) -> TurnWorkflowState:
        if not settings.nl2sql_typed_plans_enabled:
            return {"plan": None, "item": None}
        clinic_source, clinic_names = await _clinic_directory(cache, safe_message, state)
        plan, item = _select_clinical_plan(state, cache, safe_message, clinic_source, clinic_names)
        return {"plan": plan, "item": item}

    async def interpret_question(turn: TurnWorkflowState) -> TurnWorkflowState:
        started = time.perf_counter()
        interpreted = await classify_intent(
            safe_message=safe_message, state=state, raw_token_values=pii.token_to_val,
            catalog_version=snapshot_ver,
        )
        return {"interpreted": interpreted, "intent_ms": int((time.perf_counter() - started) * 1000)}

    async def answer(turn: TurnWorkflowState) -> TurnWorkflowState:
        response = await _run_chat_pipeline_inner(
            req=req, user=user, background_tasks=background_tasks, t_start=t_start,
            repo=repo, vault=vault, state=state, cache=cache, snapshot_ver=snapshot_ver,
            pii=pii, safe_message=safe_message, user_turn_id=user_turn_id, asst_turn_id=asst_turn_id,
            plan=turn.get("plan"), item=turn.get("item"), interpreted=turn.get("interpreted"),
            intent_ms=turn.get("intent_ms", 0),
        )
        return {"response": response, "stage": "responded"}

    cache = None
    try:
        workflow = StateGraph(TurnWorkflowState)
        workflow.add_node("load_context", load_context)
        workflow.add_node("protect_question", protect_question)
        workflow.add_node("route_question", route_question)
        workflow.add_node("interpret_question", interpret_question)
        workflow.add_node("answer", answer)
        workflow.add_edge(START, "load_context")
        workflow.add_edge("load_context", "protect_question")
        workflow.add_edge("protect_question", "route_question")
        workflow.add_conditional_edges(
            "route_question", lambda turn: "typed" if turn.get("item") else "interpret",
            {"typed": "answer", "interpret": "interpret_question"},
        )
        workflow.add_edge("interpret_question", "answer")
        workflow.add_edge("answer", END)
        with tracing_context(enabled=False):
            result = await workflow.compile().ainvoke({"stage": "started"}, config={"recursion_limit": 12})
        return result["response"]
    except HTTPException:
        raise
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail="Conversation is unavailable under your current clinic scope.") from exc
    except Exception as exc:
        frames = traceback.extract_tb(exc.__traceback__)
        origin = frames[-1] if frames else None
        logger.error("Chat turn failed [%s]: %s at %s:%s", asst_turn_id, type(exc).__name__,
                     origin.name if origin else "-", origin.lineno if origin else 0)
        err_msg = exc.user_message if isinstance(exc, BudgetExhausted) else "Something went wrong, please retry."
        conv_id = state.id if state is not None else (req.conversation_id or uuid.uuid4())
        if state is not None:
            try:
                await _persist_turns(
                    repo, vault, pii, conv_id, user_turn_id, asst_turn_id,
                    safe_message, "error", safe_message, err_msg, [], CarriedFilters(),
                    {}, [], snapshot_ver, t_start, user.user_id,
                    clear_pending=True, error=type(exc).__name__,
                )
            except Exception:
                logger.exception("Failed to persist error turn for conversation %s", conv_id)
        return ChatResponse(
            conversation_id=conv_id,
            turn_id=asst_turn_id,
            status="error",
            reason_code=exc.reason_code if isinstance(exc, BudgetExhausted) else "internal_error",
            question=req.message,
            answer=err_msg,
            elapsed_ms=int((time.perf_counter() - t_start) * 1000),
        )


def asks_about_population(standalone_question: str, patient_root: str | None) -> bool:
    """True when a self-contained follow-up asks about many patients rather than the prior one.

    The rewritten question keeps a patient's placeholder when it is still about that patient;
    without one, the plural of the patient-root entity ("patients") names a population.
    """
    if re.search(r"<(?:PERSON|REG_ID)_\d+>", standalone_question) or not patient_root:
        return False
    entity = patient_root.split(".")[-1].split("_")[0]
    return bool(re.search(r"\b" + re.escape(entity) + r"s\b", standalone_question, re.IGNORECASE))


def drop_scope_word_links(links: list, record_scope: str | None) -> list:
    """Drop links that only bind the record-scope word to a `stage` column."""
    return [
        link for link in links
        if not (link.target_column == "stage" and link.resolved_value.casefold() == record_scope)
    ]


async def _run_chat_pipeline_inner(
    *,
    req: ChatRequest,
    user: CurrentUser,
    background_tasks: BackgroundTasks | None,
    t_start: float,
    repo: ConversationRepo,
    vault: PIIVaultStore,
    state: Any,
    cache: Any,
    snapshot_ver: str,
    pii: Any,
    safe_message: str,
    user_turn_id: uuid.UUID,
    asst_turn_id: uuid.UUID,
    plan: ClinicalPlan | None,
    item: SQLQueryItem | None,
    interpreted: IntentContext | None,
    intent_ms: int,
) -> ChatResponse:
    step_timings: dict[str, int] = {}
    llm_metas: list[LLMCallMeta] = []

    pending = state.pending_action
    awaiting_choice = pending and pending.type != "offer_export" and pending.expires_at > datetime.now(timezone.utc)
    if item and plan:
        try:
            result = await guard_repair_execute_verify(
                query_item=item,
                standalone_question=safe_message,
                built_prompt=BuiltPrompt(schema_text="", token_count=0, included_tables=[plan.table_name]),
                pii=pii,
                role=user.role,
                catalog_tables=cache.tables,
                one_to_many_tables=cache.one_to_many_tables,
                security_tables=cache.security_tables,
                allowed_clinic_ids=user.allowed_clinic_ids,
                patient_root=cache.patient_root,
                include_inactive=plan.status != "active",
                catalog_fks=cache.fks,
                view_sources=cache.view_sources,
                allow_repair=False,
            )
        except PipelineError as exc:
            await _persist_turns(
                repo, vault, pii, state.id, user_turn_id, asst_turn_id,
                safe_message, "data_query", safe_message, exc.user_message, [],
                state.carried_filters, {}, [], snapshot_ver, t_start, user.user_id,
                error=exc.reason_code,
            )
            return ChatResponse(
                conversation_id=state.id, turn_id=asst_turn_id, question=req.message,
                status="could_not_answer", reason_code=exc.reason_code, answer=exc.user_message,
                elapsed_ms=int((time.perf_counter() - t_start) * 1000),
            )

        table = {"title": result.title, "columns": result.columns, "rows": result.rows, "sql": result.sql}
        row_count = len(result.rows)
        answer, suggestions = compose_answer(
            standalone_question=safe_message,
            tables_data=[table],
            total_rows=row_count,
            truncated=result.truncated,
            is_large_data=row_count > settings.preview_rows,
        )
        await _persist_turns(
            repo, vault, pii, state.id, user_turn_id, asst_turn_id,
            safe_message, "data_query", safe_message, answer, [plan.table_name],
            CarriedFilters(include_inactive=plan.status != "active"),
            {}, [], snapshot_ver, t_start, user.user_id,
            sql_items=[{"title": result.title, "sql": result.sql}],
            row_count=row_count, truncated=result.truncated, results_to_save=[table],
            clinical_plan=plan,
            clear_pending=row_count <= settings.preview_rows or result.truncated,
            pending_action=(
                PendingAction(
                    type="offer_export",
                    options=[PendingOption(label="PDF", value="pdf")],
                    question_ref=safe_message,
                    expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
                )
                if row_count > settings.preview_rows and not result.truncated else None
            ),
        )
        return ChatResponse(
            conversation_id=state.id, turn_id=asst_turn_id, question=req.message,
            answer=answer, tables=[{**table, "rows": result.rows[:settings.preview_rows]}],
            suggestions=suggestions, warnings=result.warnings,
            follow_up_question=suggestions[0] if suggestions else None,
            elapsed_ms=int((time.perf_counter() - t_start) * 1000),
        )

    if interpreted is None:
        raise RuntimeError("The workflow did not provide intent for the question.")
    intent_res, resolved_opt, intent_meta, noise_rep = interpreted
    if intent_meta:
        llm_metas.append(intent_meta)
    step_timings["intent_ms"] = intent_ms

    standalone_q = intent_res.standalone_question or safe_message
    norm_q = intent_res.normalized_question or standalone_q
    effective_q = norm_q
    filters = intent_res.carried_filters
    logger.info(
        "[STAGE:intent] intent=%s lang=%s parts=%d count_target=%s spans=%s filters=%s intent_ms=%d",
        intent_res.intent,
        intent_res.language,
        intent_res.parts,
        intent_res.count_target,
        [(s.raw, s.normalized, s.kind, s.match_scope) for s in intent_res.spans],
        filters.model_dump(exclude_none=True),
        step_timings.get("intent_ms", 0),
    )
    clarification_answers: dict[str, str] = {}
    clarification_question_ref = ""
    active_query_clarification = pending if awaiting_choice and pending.type == "clarify_query" else None
    if active_query_clarification and intent_res.intent in ("clarification_answer", "follow_up"):
        clarification_question_ref = active_query_clarification.question_ref
        clarification_answers = dict(active_query_clarification.clarification_answers)
        answer = (intent_res.clarification_answer or "").strip()
        if answer:
            clarification_answers[active_query_clarification.clarification_field] = answer
        elif intent_res.intent == "clarification_answer":
            msg = active_query_clarification.clarification_question
            await _persist_turns(
                repo, vault, pii, state.id, user_turn_id, asst_turn_id,
                safe_message, intent_res.intent, active_query_clarification.question_ref, msg, [],
                state.carried_filters, step_timings, llm_metas, snapshot_ver, t_start, user.user_id,
                pending_action=active_query_clarification,
            )
            return ChatResponse(
                conversation_id=state.id, turn_id=asst_turn_id, question=req.message,
                answer=pii.detokenize_text(msg), status="needs_clarification",
                suggestions=[pii.detokenize_text(option.label) for option in active_query_clarification.options],
                elapsed_ms=int((time.perf_counter() - t_start) * 1000),
            )

    # If user just confirmed a value via pending_action == confirm_value, record it in learning loop (A6)
    if resolved_opt and state.pending_action and state.pending_action.type == "confirm_value":
        await record_learned_confirmation(
            raw_term=resolved_opt.meta.get("raw", ""),
            resolved_type=resolved_opt.meta.get("entity_type", "value"),
            resolved_value=resolved_opt.value,
            target_table=resolved_opt.meta.get("target_table", ""),
            target_column=resolved_opt.meta.get("target_column", ""),
            language=intent_res.language,
        )

    # 4. Branch on non-SQL intents
    if intent_res.intent == "export":
        fmt = intent_res.export_format or "pdf"
        if not state.last_result_turn_id:
            ans = "There are no previous query results in this conversation to export yet."
            await _persist_turns(
                repo, vault, pii, state.id, user_turn_id, asst_turn_id,
                safe_message, intent_res.intent, standalone_q, ans, [], filters,
                step_timings, llm_metas, snapshot_ver, t_start, user.user_id, clear_pending=True,
            )
            return ChatResponse(
                conversation_id=state.id,
                turn_id=asst_turn_id,
                question=req.message,
                standalone_question=standalone_q,
                answer=ans,
                elapsed_ms=int((time.perf_counter() - t_start) * 1000),
            )

        tables_data = await repo.load_turn_results(state.last_result_turn_id)
        detok_tables = pii.detokenize_data(tables_data)
        job_id = await create_export_job(
            user_id=user.user_id,
            conversation_id=state.id,
            turn_id=state.last_result_turn_id,
            fmt=fmt,
        )
        if background_tasks is not None:
            background_tasks.add_task(run_export_job_task, job_id=job_id, tables_data=detok_tables, fmt=fmt)
        else:
            asyncio.create_task(run_export_job_task(job_id=job_id, tables_data=detok_tables, fmt=fmt))

        ans = f"Generating your {fmt.upper()} export in the background (Job `{job_id}`)."
        await _persist_turns(
            repo, vault, pii, state.id, user_turn_id, asst_turn_id,
            safe_message, intent_res.intent, standalone_q, ans, [], filters,
            step_timings, llm_metas, snapshot_ver, t_start, user.user_id, clear_pending=True,
        )
        return ChatResponse(
            conversation_id=state.id,
            turn_id=asst_turn_id,
            question=req.message,
            standalone_question=standalone_q,
            answer=ans,
            elapsed_ms=int((time.perf_counter() - t_start) * 1000),
            file_job_id=job_id,
            file_status="pending",
        )

    if intent_res.intent in ("meta", "out_of_scope"):
        ans = (
            "I can help query clinical records (patients, diagnoses, comorbidities, medications, visits, and clinic counts)."
            if intent_res.intent == "meta"
            else "I can only answer read-only questions about the clinical database and cannot provide medical advice or modify records."
        )
        suggestions = ["How many active patients are registered?", "Show patient summary overview"]
        await _persist_turns(
            repo, vault, pii, state.id, user_turn_id, asst_turn_id,
            safe_message, intent_res.intent, standalone_q, ans, [], filters,
            step_timings, llm_metas, snapshot_ver, t_start, user.user_id,
        )
        return ChatResponse(
            conversation_id=state.id,
            turn_id=asst_turn_id,
            question=req.message,
            standalone_question=standalone_q,
            answer=ans,
            suggestions=suggestions,
            follow_up_question=suggestions[0],
            elapsed_ms=int((time.perf_counter() - t_start) * 1000),
        )

    # 4b. A deployment fixed to one record scope declines questions about the other scope.
    from app.catalog.retrieval import record_scope_conflict

    conflicting_scope = record_scope_conflict(f"{norm_q} {safe_message}")
    if conflicting_scope:
        ans = (
            f"This assistant currently answers {settings.nl2sql_record_scope} records only, "
            f"so it cannot answer questions about {conflicting_scope} records yet."
        )
        await _persist_turns(
            repo, vault, pii, state.id, user_turn_id, asst_turn_id,
            safe_message, intent_res.intent, standalone_q, ans, [], filters,
            step_timings, llm_metas, snapshot_ver, t_start, user.user_id,
            clear_pending=True, error="record_scope_unsupported",
        )
        return ChatResponse(
            conversation_id=state.id, turn_id=asst_turn_id, question=req.message,
            standalone_question=pii.detokenize_text(standalone_q),
            status="could_not_answer", reason_code="record_scope_unsupported", answer=ans,
            elapsed_ms=int((time.perf_counter() - t_start) * 1000),
        )

    # 5. Deterministic patient resolution
    t0 = time.perf_counter()
    resolved_block: str | None = None
    # Only the identity resolver or an explicit selection may establish the current patient.
    filters.patient_id = None
    filters.patient_reg = None
    explicit_patient = bool(re.search(r"<(?:PERSON|REG_ID)_\d+>", safe_message))
    if resolved_opt and "patient_id" in resolved_opt.meta:
        pid = int(resolved_opt.meta["patient_id"])
        resolved_block = f"RESOLVED PATIENTS: id={pid}"
        filters.patient_id = pid
        filters.patient_reg = resolved_opt.value
    else:
        pat_res = await resolve_patients_before_sql(
            pii, safe_message, allowed_clinic_ids=user.allowed_clinic_ids, staff_context=safe_message,
        )
        if not pat_res.resolved_block and not pat_res.clarification_message and effective_q != safe_message:
            pat_res = await resolve_patients_before_sql(
                pii, effective_q, allowed_clinic_ids=user.allowed_clinic_ids, staff_context=safe_message,
            )
        if pat_res.clarification_message:
            pending = (
                PendingAction(
                    type="confirm_patient",
                    options=pat_res.options or [],
                    question_ref=standalone_q,
                    expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
                )
                if pat_res.options
                else None
            )
            step_timings["patient_ms"] = int((time.perf_counter() - t0) * 1000)
            suggestions = [o.label for o in (pat_res.options or [])[:3]] or ["Please specify the patient name or RCC number."]
            await _persist_turns(
                repo, vault, pii, state.id, user_turn_id, asst_turn_id,
                safe_message, intent_res.intent, standalone_q, pat_res.clarification_message, [], filters,
                step_timings, llm_metas, snapshot_ver, t_start, user.user_id,
                pending_action=pending, clear_pending=(pending is None),
            )
            return ChatResponse(
                conversation_id=state.id,
                turn_id=asst_turn_id,
                question=req.message,
                standalone_question=standalone_q,
                answer=pat_res.clarification_message,
                suggestions=suggestions,
                follow_up_question=suggestions[0],
                elapsed_ms=int((time.perf_counter() - t_start) * 1000),
            )
        resolved_block = pat_res.resolved_block
        if pat_res.resolved_ids and len(pat_res.resolved_ids) == 1:
            filters.patient_id = pat_res.resolved_ids[0]
            if pat_res.resolved_regs:
                filters.patient_reg = pat_res.resolved_regs[0]
            if pat_res.resolved_clinic and not filters.clinic:
                filters.clinic = pat_res.resolved_clinic
        elif (
            not resolved_block and not explicit_patient and intent_res.intent == "follow_up"
            and state.carried_filters.patient_id and not asks_about_population(standalone_q, cache.patient_root)
        ):
            resolved_block = f"RESOLVED PATIENTS: id={state.carried_filters.patient_id}"
            filters.patient_id = state.carried_filters.patient_id
            filters.patient_reg = state.carried_filters.patient_reg
            if not filters.clinic and state.carried_filters.clinic:
                filters.clinic = state.carried_filters.clinic
    step_timings["patient_ms"] = int((time.perf_counter() - t0) * 1000)

    # 5a. A request for one patient's record as a whole is answered by prepared queries.
    if (
        settings.nl2sql_patient_overview and settings.nl2sql_record_scope == "baseline"
        and filters.patient_id and resolved_block and not intent_res.count_target
        and intent_res.intent in ("data_query", "follow_up") and is_overview_request(safe_message)
    ):
        from app.catalog.retrieval import get_scoped_tables as _overview_scope

        sections = build_sections(filters.patient_id, cache.tables, cache.fks, _overview_scope(cache))
        try:
            found, failed = await run_sections(
                sections, filters.patient_id, role=user.role, catalog_tables=cache.tables,
                one_to_many_tables=cache.one_to_many_tables, security_tables=cache.security_tables,
                allowed_clinic_ids=user.allowed_clinic_ids, patient_root=cache.patient_root,
                clinic_or_scope_explicit=False, catalog_fks=cache.fks, record_scope="baseline",
            )
        except PipelineError as exc:
            found, failed, answer, overview_status = [], [], exc.user_message, "could_not_answer"
        else:
            answer, overview_status = describe_overview(found, failed)
        tables = [{"title": r.title, "columns": r.columns, "rows": r.rows, "sql": r.sql} for r in found]
        await _persist_turns(
            repo, vault, pii, state.id, user_turn_id, asst_turn_id,
            safe_message, intent_res.intent, standalone_q, answer, [s.table for s in sections], filters,
            step_timings, llm_metas, snapshot_ver, t_start, user.user_id,
            sql_items=[{"title": r.title, "sql": r.sql} for r in found],
            row_count=sum(len(r.rows) for r in found), results_to_save=tables, clear_pending=True,
        )
        return ChatResponse(
            conversation_id=state.id, turn_id=asst_turn_id, question=req.message,
            standalone_question=pii.detokenize_text(standalone_q), answer=answer, tables=tables,
            status=overview_status, elapsed_ms=int((time.perf_counter() - t_start) * 1000),
        )

    # 5b. Unified Entity & Schema-Term Linking (B1-B3: fail-open before SQL)
    unknown_or_near = []
    if noise_rep:
        unknown_or_near = list(noise_rep.unknown_tokens) + [r for r, _ in noise_rep.near_known_tokens]
    class EntityWorkflowState(TypedDict, total=False):
        outcome: LinkingOutcome
        ambiguous: bool

    async def link_entities(_: EntityWorkflowState) -> EntityWorkflowState:
        return {"outcome": await link_spans(
            spans=intent_res.spans,
            unknown_or_near_tokens=unknown_or_near,
            catalog_version=snapshot_ver,
        )}

    async def assess_links(linked: EntityWorkflowState) -> EntityWorkflowState:
        return {"ambiguous": linked["outcome"].status == "ambiguous"}

    entity_workflow = StateGraph(EntityWorkflowState)
    entity_workflow.add_node("link_entities", link_entities)
    entity_workflow.add_node("assess_links", assess_links)
    entity_workflow.add_edge(START, "link_entities")
    entity_workflow.add_edge("link_entities", "assess_links")
    entity_workflow.add_edge("assess_links", END)
    linked = await entity_workflow.compile().ainvoke({"ambiguous": False})
    link_out = linked["outcome"]
    pipeline_trace: dict[str, Any] = {
        "noise": {
            "score": noise_rep.noise_score if noise_rep else 0.0,
            "is_noisy": noise_rep.is_noisy if noise_rep else False,
        },
        "linking": link_out.trace,
        "vector_disabled": link_out.vector_disabled,
    }

    if linked["ambiguous"]:
        opts = [
            PendingOption(
                label=f"{o.value} ({o.entity_type})",
                value=o.value,
                meta={"raw": link_out.ask_raw, "entity_type": o.entity_type, "target_table": o.target_table, "target_column": o.target_column},
            )
            for o in link_out.ask_options
        ]
        pending = PendingAction(
            type="confirm_value",
            options=opts,
            question_ref=standalone_q,
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
        )
        msg = f"Did you mean one of these for '{link_out.ask_raw}'?\n" + "\n".join(f"- {o.label}" for o in opts)
        await _persist_turns(
            repo, vault, pii, state.id, user_turn_id, asst_turn_id,
            safe_message, intent_res.intent, standalone_q, msg, [], filters,
            step_timings, llm_metas, snapshot_ver, t_start, user.user_id,
            pending_action=pending, pipeline_trace=pipeline_trace,
        )
        return ChatResponse(
            conversation_id=state.id,
            turn_id=asst_turn_id,
            question=req.message,
            standalone_question=pii.detokenize_text(standalone_q),
            answer=msg,
            suggestions=[o.value for o in opts],
            follow_up_question=opts[0].value if opts else None,
            elapsed_ms=int((time.perf_counter() - t_start) * 1000),
        )

    # The record scope is applied by the SQL guard on every source that has a stage. A link
    # from the scope word to one view's stage column must not make that view mandatory.
    from app.catalog.retrieval import effective_record_scope as _scope_of

    link_out.resolved_values = drop_scope_word_links(
        link_out.resolved_values, _scope_of(f"{standalone_q} {safe_message}"),
    )
    resolved_values_lines = [
        (
            f"\"{lk.raw}\" -> {lk.target_table}.{lk.target_column} {lk.resolved_value}"
            if lk.resolved_value.upper().startswith("ILIKE ")
            else f"\"{lk.raw}\" -> {lk.target_table}.{lk.target_column} = '{lk.resolved_value}'"
        )
        for lk in link_out.resolved_values
    ]
    unresolved_terms_lines = [ut for ut, _ in link_out.unresolved_terms]
    linked_tables = [lk.target_table for lk in link_out.resolved_values] + link_out.schema_evidence_tables
    required_fields = {
        (link.target_table, link.target_column) for link in link_out.resolved_values
        if link.target_column
    }
    interpretation_str = None
    if link_out.resolved_values or norm_q.lower() != safe_message.lower():
        matches_desc = ", ".join(f"{lk.resolved_value} (matched from '{lk.raw}')" for lk in link_out.resolved_values)
        interpretation_str = f"Interpreted as: {pii.detokenize_text(norm_q)}" + (f" [{matches_desc}]" if matches_desc else "")

    from app.catalog.retrieval import detect_explicit_scope, effective_record_scope, get_scoped_tables

    _clinic_or_scope_explicit = detect_explicit_scope(f"{effective_q} {safe_message}", cache, filters)
    _record_scope = effective_record_scope(f"{effective_q} {safe_message}")
    scoped_tables = get_scoped_tables(cache)
    original_question = f"{safe_message} {clarification_question_ref}".strip()
    all_unresolved = bool(link_out.unresolved_terms) and not link_out.resolved_values and not link_out.schema_concepts
    group_terms = [
        (concept, [(candidate.target_table, candidate.target_column, candidate.value) for candidate in candidates])
        for concept, candidates in link_out.group_terms
    ]

    prior_plan = plan_independent_sections(
        intent_res, has_shared_conditions=bool(group_terms or clarification_question_ref),
    )
    eligible_catalog = {
        name: table for name, table in cache.tables.items()
        if table.kind != "security" and (scoped_tables is None or name in scoped_tables)
    }

    class SchemaWorkflowState(TypedDict, total=False):
        retrieval: RetrievalResult
        needs_clarification: bool
        prompt: BuiltPrompt
        examples: list[CatalogExample]
        coverage: Coverage
        projections: set[tuple[str, str]]
        projected_filter_candidates: set[tuple[str, str]]
        expansions: int

    # Without an explicit clinic or patient restriction, clinical twins cover
    # the user's full authorized population rather than one arbitrarily ranked branch.
    grounded_sections = [
        section.model_copy(update={"clinic_scope": "combined"})
        if section.clinic_scope is None and not _clinic_or_scope_explicit
        and not resolved_block and len(user.allowed_clinic_ids or []) > 1 else section
        for section in intent_res.sections[:4]
    ]
    retrieval_request = RetrievalRequest(
        effective_q, grounded_sections, eligible_catalog, cache.view_sources, clinic=filters.clinic,
    )

    async def search_context(focused: str) -> RetrievalResult:
        return await retrieve_schema(
            focused, carried_filters=filters, raw_question=original_question,
            extra_evidence_tables=linked_tables,
        )

    async def retrieve_context(_: SchemaWorkflowState) -> SchemaWorkflowState:
        started = time.perf_counter()
        ranked, coverage = await ground(retrieval_request, search_context)
        step_timings["retrieval_ms"] = int((time.perf_counter() - started) * 1000)
        return {"retrieval": ranked, "coverage": coverage}

    async def expand_context(context: SchemaWorkflowState) -> SchemaWorkflowState:
        ranked, coverage = await ground(
            retrieval_request, search_context,
            previous=context["retrieval"], missing=context["coverage"].missing,
        )
        return {"retrieval": ranked, "coverage": coverage, "expansions": context.get("expansions", 0) + 1}

    async def check_context(context: SchemaWorkflowState) -> SchemaWorkflowState:
        selected = context["retrieval"]
        needs_clarification = selected.needs_clarification and not context["coverage"].table_pins and not group_terms and (
            not intent_res.spans or all_unresolved
        )
        return {"needs_clarification": needs_clarification}

    async def resolve_joins(context: SchemaWorkflowState) -> SchemaWorkflowState:
        focus = (
            focused_sources(grounded_sections, context["coverage"], eligible_catalog)
            if intent_res.intent == "data_query" and (context["coverage"].combined_sources or not group_terms and not unresolved_terms_lines) else None
        )
        if focus is not None:
            # A view the user named through an approved synonym (e.g. "doctor") stays in context.
            focus |= {
                entry.table.table_name for entry in context["retrieval"].tables
                if entry.table.kind == "view" and entry.table.table_name != cache.patient_root
                and any(e.startswith("synonym:") and e not in ("synonym:patient", "synonym:patients") for e in entry.evidence)
            }
        selected, meta = await prune_schema_candidates(
            original_question=original_question, normalized_question=effective_q,
            required_tables=tuple(dict.fromkeys([*sorted({table for table, _ in required_fields}), *context["coverage"].table_pins])),
            retrieval=context["retrieval"], max_tables=8, fks=cache.fks,
            patient_root=cache.patient_root,
            catalog_tables=eligible_catalog,
            base_to_views=cache.base_to_views,
            focused_tables=focus,
            single_clinic=bool(filters.clinic) or any(
                section.clinic_scope == "single" for section in intent_res.sections or []
            ),
        )
        if meta:
            llm_metas.append(meta)
        return {"retrieval": selected}

    async def build_context(context: SchemaWorkflowState) -> SchemaWorkflowState:
        selected = {entry.table.table_name for entry in context["retrieval"].tables}
        examples = [
            example for example in context["retrieval"].examples
            if example.tables and set(example.tables).issubset(selected)
        ][:2]
        grounded = context["coverage"]
        mandatory = set(grounded.table_pins) | {table for table, _ in required_fields}
        if mandatory - selected:
            return {}
        projections = set(grounded.field_pins)
        if not intent_res.count_target and not prior_plan and not any(section.requested_fields for section in grounded_sections):
            # Related clinical labels can be shown as evidence without being
            # treated as an approved value binding or a complete disease family.
            for _, candidates in [*link_out.group_terms, *link_out.unresolved_terms]:
                visible_labels = {
                    (candidate.target_table, candidate.target_column)
                    for candidate in candidates
                    if candidate.target_table in selected
                    and candidate.target_table in link_out.schema_evidence_tables
                    and eligible_catalog[candidate.target_table].kind == "view"
                    and any(
                        column.column_name == candidate.target_column and not column.is_sensitive
                        and column.role in {"label", "category"}
                        for column in eligible_catalog[candidate.target_table].columns
                    )
                }
                if len(visible_labels) == 1:
                    projections.update(visible_labels)
        display_evidence = {
            (name, column.column_name)
            for name in selected if eligible_catalog[name].kind in {"table", "view"}
            for column in eligible_catalog[name].columns
            if column.role == "label" and not column.is_sensitive
            and column.column_name in eligible_catalog[name].display_columns
        } if not prior_plan else set()
        plan = {
            "sections": [section.model_dump(exclude_none=True) for section in grounded_sections],
            "required_sources": sorted(mandatory),
            "required_source_groups": [sorted(group) for group in grounded.combined_sources],
            "output_fields": sorted(projections),
            "canonical_names_for_projected_catalog_evidence": sorted(display_evidence),
            "value_fields": sorted(required_fields),
            "count_grain": intent_res.count_target,
            "grouping": intent_res.count_grouping,
            "scope": _record_scope,
            "filters": filters.model_dump(exclude_none=True, exclude={"patient_id", "patient_reg", "extra_notes"}),

        }
        prompt = build_schema_prompt(
            effective_q, context["retrieval"], resolved_values=resolved_values_lines,
            unresolved_terms=unresolved_terms_lines, base_to_views=cache.base_to_views,
            clinic_or_scope_explicit=_clinic_or_scope_explicit, record_scope=_record_scope,
            group_terms=group_terms, required_fields=required_fields | projections,
            required_tables=mandatory, grounded_plan=plan,
        )
        return {"prompt": prompt, "examples": examples, "projections": projections,
                "projected_filter_candidates": display_evidence}

    schema_workflow = StateGraph(SchemaWorkflowState)
    schema_workflow.add_node("retrieve", retrieve_context)
    schema_workflow.add_node("check_context", check_context)
    schema_workflow.add_node("resolve_joins", resolve_joins)
    schema_workflow.add_node("build_context", build_context)
    schema_workflow.add_edge(START, "retrieve")
    schema_workflow.add_edge("retrieve", "check_context")
    schema_workflow.add_node("expand_context", expand_context)
    schema_workflow.add_edge("expand_context", "check_context")

    def route_context(context) -> str:
        return context_route(
            missing=context["coverage"].missing,
            expansions=context.get("expansions", 0),
            limit=settings.nl2sql_context_expansions,
            ambiguous=context["needs_clarification"],
        )
    schema_workflow.add_conditional_edges(
        "check_context", route_context,
        {"clarify": END, "uncovered": END, "expand": "expand_context", "continue": "resolve_joins"},
    )
    schema_workflow.add_edge("resolve_joins", "build_context")
    schema_workflow.add_edge("build_context", END)
    context = await schema_workflow.compile().ainvoke({"needs_clarification": False})
    retrieval = context["retrieval"]
    pipeline_trace["retrieval"] = {
        "tables": [{"table": rt.table.table_name, "row_count": rt.table.row_count} for rt in retrieval.tables],
        "confidence": retrieval.confidence,
        "needs_clarification": retrieval.needs_clarification,
        "requirement_tables": list(context["coverage"].table_pins),
        "missing_requirements": list(context["coverage"].missing),
    }


    if context["needs_clarification"]:
        opts = [PendingOption(label=o, value=o) for o in retrieval.clarification_options]
        pending = PendingAction(
            type="clarify_table",
            options=opts,
            question_ref=standalone_q,
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
        )
        msg = "Could you clarify which clinical area you want to query?\n" + "\n".join(f"- {o}" for o in retrieval.clarification_options)
        await _persist_turns(
            repo, vault, pii, state.id, user_turn_id, asst_turn_id,
            safe_message, intent_res.intent, standalone_q, msg, [], filters,
            step_timings, llm_metas, snapshot_ver, t_start, user.user_id,
            pending_action=pending, pipeline_trace=pipeline_trace,
        )
        return ChatResponse(
            conversation_id=state.id,
            turn_id=asst_turn_id,
            question=req.message,
            standalone_question=pii.detokenize_text(standalone_q),
            answer=msg,
            suggestions=retrieval.clarification_options,
            follow_up_question=opts[0].value if opts else None,
            elapsed_ms=int((time.perf_counter() - t_start) * 1000),
        )

    if "prompt" not in context:
        msg = "I could not verify that the available schema covers all requested information."
        await _persist_turns(
            repo, vault, pii, state.id, user_turn_id, asst_turn_id,
            safe_message, intent_res.intent, standalone_q, msg, [], filters,
            step_timings, llm_metas, snapshot_ver, t_start, user.user_id,
            pipeline_trace=pipeline_trace, error="context_coverage",
        )
        return ChatResponse(
            conversation_id=state.id, turn_id=asst_turn_id, question=req.message,
            status="could_not_answer", reason_code="context_coverage", answer=msg,
            elapsed_ms=int((time.perf_counter() - t_start) * 1000),
        )

    built_prompt = context["prompt"]
    top_golden = context["examples"]

    pipeline_trace["schema_context"] = {
        "tables": built_prompt.included_tables,
        "tokens": built_prompt.token_count,
        "columns": built_prompt.included_columns,
        "relationships": built_prompt.included_relationships,
        "reviewed_rule_tables": built_prompt.reviewed_rule_tables,
        "dropped_for_budget": built_prompt.dropped_for_budget,
    }
    logger.info(
        "[STAGE:prompt_context] tables=%s tokens=%d dropped=%d",
        built_prompt.included_tables,
        built_prompt.token_count,
        len(built_prompt.dropped_for_budget),
    )
    if settings.app_env.lower() == "dev":
        logger.debug("[STAGE:prompt_context_dev] schema=%s", sanitize_for_log(built_prompt.schema_text, max_len=4000))

    # 7 & 8. SQL Generation + Guard/Repair/Execute/Verify wrapped in B4 error boundary
    exec_results: list[ExecutedQueryResult] = []
    query_items: list[tuple[SQLQueryItem, Any, str]] = []
    incomplete_parts: list[str] = []
    failed_parts: list[str] = []
    cache_candidate = None
    cache_scope = f"{user.user_id}:{user.role}:{state.id}:{sorted(user.allowed_clinic_ids or [])}"
    is_complex = prior_plan is not None
    class GenerationState(TypedDict, total=False):
        split: bool
        plan: PlannerOutput
        result: SQLGenerationResult
        fallback: bool

    async def select_plan(_: GenerationState) -> GenerationState:
        if not is_complex:
            return {"split": False}
        return {"split": True, "plan": prior_plan}

    async def generate_parts(state: GenerationState) -> GenerationState:
        plan = state["plan"]
        async def _gen_sub(sq_text: str):
            sub_ret = await retrieve_schema(sq_text, carried_filters=filters)
            sub_prompt = build_schema_prompt(
                sq_text, sub_ret,
                resolved_values=resolved_values_lines,
                unresolved_terms=unresolved_terms_lines,
                base_to_views=cache.base_to_views,
                clinic_or_scope_explicit=_clinic_or_scope_explicit,
                record_scope=effective_record_scope(sq_text) or _record_scope,
                group_terms=group_terms,
            )
            gen, g_meta, _ = await generate_sql_structured(
                standalone_question=sq_text,
                built_prompt=sub_prompt,
                carried_filters=filters,
                resolved_block=resolved_block,
                snapshot_version=snapshot_ver,
            )
            return gen, g_meta, sub_prompt, sq_text

        sub_results = await asyncio.gather(
            *[_gen_sub(sq.question) for sq in plan.sub_questions], return_exceptions=True,
        )
        for sub_question, sub_result in zip(plan.sub_questions, sub_results, strict=True):
            if isinstance(sub_result, asyncio.CancelledError):
                raise sub_result
            if isinstance(sub_result, Exception):
                logger.warning("Could not generate SQL for a planned part: %s", type(sub_result).__name__)
                failed_parts.append(sub_question.question)
                continue
            gen, g_meta, sub_p, sq_text = sub_result
            if g_meta:
                llm_metas.append(g_meta)
            if gen.status != "ok" or not gen.queries:
                incomplete_parts.append(gen.clarification_question or sq_text)
                continue
            for qi in gen.queries:
                query_items.append((qi, sub_p, sq_text))
        return {"fallback": bool(not query_items and incomplete_parts)}

    async def generate_candidate(_: GenerationState) -> GenerationState:
        incomplete_parts.clear()
        result, usage = await generate_with_clarification_retry(
            GenerationRequest(
                standalone_question=effective_q,
                built_prompt=built_prompt,
                carried_filters=filters,
                resolved_block=resolved_block,
                snapshot_version=snapshot_ver,
                raw_question=safe_message,
                golden_examples=top_golden,
                cache_scope=cache_scope,
                clarification_answers=clarification_answers,
                clarification_question_ref=clarification_question_ref,
                has_group_terms=bool(group_terms),
                has_unresolved_values=bool(link_out.unresolved_terms),
            ),
            generate_sql_structured,
        )
        llm_metas.extend(usage)
        return {"result": result}

    try:
        t0 = time.perf_counter()
        generation_workflow = StateGraph(GenerationState)
        generation_workflow.add_node("select_plan", select_plan)
        generation_workflow.add_node("generate_parts", generate_parts)
        generation_workflow.add_node("generate_candidate", generate_candidate)
        generation_workflow.add_edge(START, "select_plan")
        generation_workflow.add_conditional_edges(
            "select_plan", lambda stage: "split" if stage["split"] else "single",
            {"split": "generate_parts", "single": "generate_candidate"},
        )
        generation_workflow.add_conditional_edges(
            "generate_parts", lambda stage: "fallback" if stage["fallback"] else "complete",
            {"fallback": "generate_candidate", "complete": END},
        )
        generation_workflow.add_edge("generate_candidate", END)
        generated = await generation_workflow.compile().ainvoke({"split": False})
        is_complex = generated["split"]
        gen_res = generated.get("result")
        if gen_res is not None:
            if gen_res.status != "ok" or not gen_res.queries:
                msg = (
                    gen_res.coverage_explanation if gen_res.status == "out_of_scope"
                    else gen_res.clarification_question if gen_res.status == "needs_clarification"
                    else ""
                ).strip()
                query_clarification = make_query_clarification(
                    gen_res, standalone_q, clarification_answers,
                    has_group_scope=bool(group_terms or clarification_question_ref),
                )
                if gen_res.status == "needs_clarification" and query_clarification is None:
                    if group_terms:
                        concepts = ", ".join(concept for concept, _ in group_terms)
                        msg = f"I couldn’t verify a catalog mapping that covers the full requested group: {concepts}."
                    else:
                        msg = "I couldn’t produce a query from the available schema and the criteria you provided."
                msg = msg or "I couldn’t produce a query for this request."
                suggestions = [
                    pii.detokenize_text(option.label) for option in query_clarification.options
                ] if query_clarification else []
                await _persist_turns(
                    repo, vault, pii, state.id, user_turn_id, asst_turn_id,
                    safe_message, intent_res.intent, standalone_q, msg, [], filters,
                    step_timings, llm_metas, snapshot_ver, t_start, user.user_id,
                    pending_action=query_clarification,
                    clear_pending=query_clarification is None, pipeline_trace=pipeline_trace,
                )
                return ChatResponse(
                    conversation_id=state.id,
                    turn_id=asst_turn_id,
                    question=req.message,
                    standalone_question=pii.detokenize_text(standalone_q),
                    answer=pii.detokenize_text(msg),
                    status="needs_clarification" if query_clarification else "could_not_answer",
                    suggestions=suggestions,
                    follow_up_question=pii.detokenize_text(msg) if query_clarification else None,
                    elapsed_ms=int((time.perf_counter() - t_start) * 1000),
                )
            cache_candidate = gen_res
            for qi in gen_res.queries:
                query_items.append((qi, built_prompt, effective_q))
        step_timings["sql_gen_ms"] = int((time.perf_counter() - t0) * 1000)

        t0 = time.perf_counter()
        count_target = intent_res.count_target if not is_complex and len(query_items) == 1 else None
        output_fields = set()
        if not count_target and not is_complex:
            output_fields.update(context.get("projections", context["coverage"].field_pins))
            if settings.nl2sql_controlled_projections and not any(section.requested_fields for section in intent_res.sections):
                for name in context["coverage"].table_pins:
                    table = eligible_catalog[name]
                    if table.reviewed:
                        output_fields.update(
                            (name, col.column_name) for col in table.columns
                            if col.column_name in table.display_columns and not col.is_sensitive
                        )
        section_error: PipelineError | None = None
        for qi, bp, sq_text in query_items:
            try:
                er = await guard_repair_execute_verify(
                    query_item=qi,
                    standalone_question=sq_text,
                    built_prompt=bp,
                    pii=pii,
                    role=user.role,
                    catalog_tables=cache.tables,
                    one_to_many_tables=cache.one_to_many_tables,
                    security_tables=cache.security_tables,
                    allowed_clinic_ids=user.allowed_clinic_ids,
                    patient_root=cache.patient_root,
                    include_inactive=filters.include_inactive,
                    include_missing=filters.include_missing,
                    clinic_or_scope_explicit=_clinic_or_scope_explicit,
                    count_target_override=count_target,
                    required_patient_id=filters.patient_id if resolved_block else None,
                    required_fields=required_fields if not is_complex else None,
                    intent_requirements=intent_res.model_dump_json(
                        include={"sections", "count_target", "count_grouping", "independent_sections"},
                    ),
                    required_projections=output_fields if len(query_items) == 1 else None,
                    projected_filter_candidates=context.get("projected_filter_candidates"),
                    combined_count=count_target is not None and intent_res.count_grouping == "combined",
                    combined_sources=context["coverage"].combined_sources if not is_complex and len(query_items) == 1 else (),
                    review_intent=(
                        any(section.record_match in {"absent", "undocumented"} for section in intent_res.sections)
                        or bool(group_terms) and any(
                            token in sq_text.casefold().split() for token in ("and", "both", "or")
                        )
                    ),
                    base_to_views=cache.base_to_views,
                    view_sources=cache.view_sources,
                    unresolved_terms=link_out.unresolved_terms,
                    record_scope=_record_scope,
                    catalog_fks=cache.fks,
                )
                llm_metas.extend(er.repair_metas)
                llm_metas.extend(er.review_metas)
                exec_results.append(er)
            except PipelineError as exc:
                # One failed section of a record listing must not discard the others. Counts,
                # single queries and security rejections still fail as a whole.
                separable = (
                    len(query_items) > 1 and not intent_res.count_target
                    and isinstance(exc, (RepairExhausted, ExecutionFailed, QueryTimeout))
                )
                if not is_complex and not separable:
                    raise
                section_error = exc
                failed_parts.append(f"{sq_text if is_complex else qi.title} ({exc.user_message})")
        if not is_complex and section_error and not exec_results:
            raise section_error
        if not is_complex and intent_res.count_grouping == "combined" and intent_res.count_target and len(query_items) != 1:
            raise RepairExhausted("A combined count requires one aggregate over the requested population.")
        if not is_complex and len(query_items) > 1 and output_fields:
            published = [er for er in exec_results if not er.not_found_message]
            for result in published:
                sources = query_sources(result.sql)
                equivalent = sources | set().union(*(cache.view_sources.get(name, set()) for name in sources))
                needed = {column for table, column in output_fields if table in equivalent}
                shown = {column.casefold() for column in result.columns}
                # A lookup foreign key appears under its name without the `_id` suffix.
                lookup_ids = {column for _, column in lookup_foreign_keys(cache.fks, cache.tables)}
                if any(
                    column not in shown and not (column in lookup_ids and column.removesuffix("_id") in shown)
                    for column in needed
                ):
                    raise RepairExhausted("A query in the combined response omitted required output fields.")
        if not is_complex and not failed_parts and not covers_batch_sources(
            [er.sql for er in exec_results if not er.not_found_message], context["coverage"].combined_sources,
        ):
            raise RepairExhausted("The executed queries did not cover all required clinical sources.")
        step_timings["exec_ms"] = int((time.perf_counter() - t0) * 1000)
    except PipelineError as pe:
        pipeline_trace["error"] = {"reason_code": pe.reason_code, "detail": pe.detail}
        from app.learning.failure_capture import capture_failure
        capture_failure(
            reason_code=pe.reason_code,
            detail=pe.detail,
            standalone_question=standalone_q,
            catalog_version=snapshot_ver,
        )
        requires_clarification = pe.reason_code == "clarification_required"
        sugg = [pe.user_message] if requires_clarification else [
            "Try rephrasing with a specific condition or clinic", "Show active patient counts",
        ]
        await _persist_turns(
            repo, vault, pii, state.id, user_turn_id, asst_turn_id,
            safe_message, intent_res.intent, standalone_q, pe.user_message, [], filters,
            step_timings, llm_metas, snapshot_ver, t_start, user.user_id,
            clear_pending=True, pipeline_trace=pipeline_trace, error=f"{pe.reason_code}: {pe.detail}",
        )
        return ChatResponse(
            conversation_id=state.id,
            turn_id=asst_turn_id,
            status="ok" if requires_clarification else "could_not_answer",
            reason_code=pe.reason_code,
            question=req.message,
            standalone_question=pii.detokenize_text(standalone_q),
            interpretation=interpretation_str,
            answer=pe.user_message,
            suggestions=sugg,
            follow_up_question=sugg[0],
            elapsed_ms=int((time.perf_counter() - t_start) * 1000),
        )

    # Check post-SQL not_found_message (B3 fail-closed after SQL)
    not_found_msg = next((er.not_found_message for er in exec_results if er.not_found_message), None)
    if (
        cache_candidate is not None
        and not incomplete_parts and not failed_parts
        and len(exec_results) == len(cache_candidate.queries)
        and all(not result.repair_metas and not result.warnings and not result.not_found_message for result in exec_results)
    ):
        await remember_validated_sql(cache_candidate)

    if not_found_msg and all(er.not_found_message or not er.rows for er in exec_results):
        await _persist_turns(
            repo, vault, pii, state.id, user_turn_id, asst_turn_id,
            safe_message, intent_res.intent, standalone_q, not_found_msg, [], filters,
            step_timings, llm_metas, snapshot_ver, t_start, user.user_id,
            clear_pending=True, pipeline_trace=pipeline_trace,
        )
        return ChatResponse(
            conversation_id=state.id,
            turn_id=asst_turn_id,
            question=req.message,
            standalone_question=pii.detokenize_text(standalone_q),
            interpretation=interpretation_str,
            answer=not_found_msg,
            elapsed_ms=int((time.perf_counter() - t_start) * 1000),
        )

    incomplete_parts.extend(er.not_found_message for er in exec_results if er.not_found_message)
    exec_results = [er for er in exec_results if not er.not_found_message]

    # 9. Compose Answer + Detokenize + Persist
    full_tables = [
        {"title": er.title, "columns": er.columns, "rows": er.rows, "sql": er.sql}
        for er in exec_results
    ]
    total_rows = sum(len(er.rows) for er in exec_results)
    is_large = total_rows > settings.preview_rows
    any_truncated = any(er.truncated for er in exec_results)
    exact_cnt = next((er.exact_count for er in exec_results if er.exact_count is not None), None)
    auto_note = next((er.auto_corrected_note for er in exec_results if er.auto_corrected_note), None)
    all_warnings = [w for er in exec_results for w in er.warnings]
    if link_out.vector_disabled or retrieval.vector_disabled:
        vec_warn = "Vector scoring disabled: retrieval fell back to lexical/trigram matching."
        if vec_warn not in all_warnings:
            all_warnings.append(vec_warn)
    all_rewrites = [r for er in exec_results for r in er.rewrites]
    filters_with_links = filters.model_dump()
    if link_out.linked:
        filters_with_links["linked_entities"] = [
            {
                "raw": lk.raw,
                "resolved_value": lk.resolved_value,
                "target_table": lk.target_table,
                "target_column": lk.target_column,
                "entity_type": lk.entity_type,
            }
            for lk in link_out.linked
        ]

    used_tables = list(dict.fromkeys(t for _, bp, _ in query_items for t in bp.included_tables))
    pipeline_trace["prompt_tables"] = used_tables
    pipeline_trace["guard_rewrites"] = all_rewrites
    if auto_note:
        pipeline_trace["zero_row_diagnosis"] = auto_note
    logger.info(
        "Pipeline turn_id=%s retrieved=%s prompt_tables=%s rewrites=%s rows=%d",
        asst_turn_id,
        [(rt.table.table_name, rt.table.row_count) for rt in retrieval.tables[:8]],
        used_tables,
        all_rewrites,
        total_rows,
    )
    class ResponseWorkflowState(TypedDict, total=False):
        answer: str
        suggestions: list[str]
        pending: PendingAction | None
        preview: list[dict[str, Any]]
        response: ChatResponse

    async def compose_response(_: ResponseWorkflowState) -> ResponseWorkflowState:
        ans_safe, suggestions = compose_answer(
            standalone_question=standalone_q,
            tables_data=full_tables,
            total_rows=total_rows,
            truncated=any_truncated,
            exact_count=exact_cnt,
            auto_corrected_note=auto_note,
            is_large_data=is_large,
            used_tables=used_tables,
            catalog_tables=cache.tables,
            fks=cache.fks,
        )

        if incomplete_parts:
            unresolved = "\n".join(f"- {part}" for part in incomplete_parts)
            notice = f"I need more information for these parts:\n{unresolved}"
            ans_safe = f"{ans_safe}\n\n{notice}" if exec_results else notice

        if failed_parts:
            failures = "\n".join(f"- {part}" for part in failed_parts)
            notice = f"These parts could not be completed:\n{failures}"
            ans_safe = f"{ans_safe}\n\n{notice}" if exec_results or incomplete_parts else notice

        pending_next = (
            PendingAction(
                type="offer_export",
                options=[PendingOption(label="PDF", value="pdf")],
                question_ref=standalone_q,
                expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
            )
            if is_large and not any_truncated
            else None
        )

        # Preview rows for chat response if large
        preview_tables = (
            [
                {"title": t["title"], "columns": t["columns"], "rows": t["rows"][: settings.preview_rows], "sql": t["sql"]}
                for t in full_tables
            ]
            if is_large
            else full_tables
        )

        pipeline_trace["executed_sql"] = [er.sql for er in exec_results]

        return {
            "answer": ans_safe, "suggestions": suggestions,
            "pending": pending_next, "preview": preview_tables,
        }

    async def publish_response(composed: ResponseWorkflowState) -> ResponseWorkflowState:
        ans_safe = composed["answer"]
        suggestions = composed["suggestions"]
        pending_next = composed["pending"]
        preview_tables = composed["preview"]
        # Persist tokenized turns + full turn_results
        await _persist_turns(
            repo, vault, pii, state.id, user_turn_id, asst_turn_id,
            safe_message, intent_res.intent, standalone_q, ans_safe, used_tables, filters,
            step_timings, llm_metas, snapshot_ver, t_start, user.user_id,
            sql_items=[{"title": er.title, "sql": er.sql} for er in exec_results],
            row_count=total_rows,
            truncated=any_truncated,
            results_to_save=full_tables,
            pending_action=pending_next,
            clear_pending=(pending_next is None),
            interpretation=interpretation_str,
            rewrites=all_rewrites,
            warnings=all_warnings,
            filters_dict=filters_with_links,
            pipeline_trace=pipeline_trace,
        )

        response = ChatResponse(
            conversation_id=state.id,
            turn_id=asst_turn_id,
            question=req.message,
            standalone_question=pii.detokenize_text(standalone_q),
            interpretation=interpretation_str,
            answer=pii.detokenize_text(ans_safe),
            tables=preview_tables,
            suggestions=suggestions,
            follow_up_question=suggestions[0] if suggestions else None,
            elapsed_ms=int((time.perf_counter() - t_start) * 1000),
            warnings=all_warnings,
            status=(
                "partial" if exec_results and (incomplete_parts or failed_parts)
                else "could_not_answer" if failed_parts
                else "needs_clarification" if incomplete_parts
                else "ok"
            ),
        )
        logger.info(
            "[STAGE:response] status=%s rows=%d total_ms=%d step_timings=%s llm_calls=%d total_tokens=%d",
            response.status,
            total_rows,
            response.elapsed_ms,
            step_timings,
            len(llm_metas),
            sum(m.total_tokens for m in llm_metas),
        )
        return {"response": response}

    response_workflow = StateGraph(ResponseWorkflowState)
    response_workflow.add_node("compose_response", compose_response)
    response_workflow.add_node("publish_response", publish_response)
    response_workflow.add_edge(START, "compose_response")
    response_workflow.add_edge("compose_response", "publish_response")
    response_workflow.add_edge("publish_response", END)
    reply = await response_workflow.compile().ainvoke({"suggestions": []})
    return reply["response"]


async def _persist_turns(
    repo: ConversationRepo,
    vault: PIIVaultStore,
    pii: Any,
    conv_id: uuid.UUID,
    user_turn_id: uuid.UUID,
    asst_turn_id: uuid.UUID,
    safe_message: str,
    intent: str,
    standalone_q: str,
    ans_safe: str,
    tables: list[str],
    filters: CarriedFilters,
    step_timings: dict[str, int],
    llm_metas: list[LLMCallMeta],
    snapshot_ver: str,
    t_start: float,
    user_id: str,
    sql_items: list[dict[str, Any]] | None = None,
    row_count: int = 0,
    truncated: bool = False,
    results_to_save: list[dict[str, Any]] | None = None,
    pending_action: PendingAction | None = None,
    clear_pending: bool = False,
    interpretation: str | None = None,
    rewrites: list[str] | None = None,
    warnings: list[str] | None = None,
    filters_dict: dict[str, Any] | None = None,
    pipeline_trace: dict[str, Any] | None = None,
    error: str | None = None,
    clinical_plan: PatientQueryPlan | VisitQueryPlan | DiagnosisQueryPlan | None = None,
) -> None:
    pt = sum(m.prompt_tokens for m in llm_metas)
    ct = sum(m.completion_tokens for m in llm_metas)
    cost = sum((m.cost_usd or 0.0) for m in llm_metas)
    models = {m.call_name: m.model for m in llm_metas}
    latency = int((time.perf_counter() - t_start) * 1000)

    resolved_entities = None
    if results_to_save:
        resolved_entities = {}
        if isinstance(clinical_plan, PatientQueryPlan):
            resolved_entities["patient_query_plan"] = clinical_plan.model_dump()
        elif isinstance(clinical_plan, VisitQueryPlan):
            resolved_entities["visit_query_plan"] = clinical_plan.model_dump()

    async with repo.turn_transaction(conv_id) as transaction_repo:
        turn_idx = await transaction_repo.next_turn_idx(conv_id)
        await transaction_repo.save_turn(
            Turn(
                id=user_turn_id,
                conversation_id=conv_id,
                idx=turn_idx,
                role="user",
                text_tokenized=safe_message,
                intent=intent,
                standalone_question=standalone_q,
                filters=filters_dict or filters.model_dump(),
            )
        )
        await transaction_repo.save_turn(
            Turn(
                id=asst_turn_id,
                conversation_id=conv_id,
                idx=turn_idx + 1,
                role="assistant",
                text_tokenized=ans_safe,
                intent=intent,
                standalone_question=standalone_q,
                sql=sql_items,
                tables=tables,
                filters=filters_dict or filters.model_dump(),
                row_count=row_count,
                truncated=truncated,
                latency_ms=latency,
                step_timings=step_timings,
                prompt_tokens=pt,
                completion_tokens=ct,
                cost_usd=cost,
                model_versions=models,
                snapshot_version=snapshot_ver,
                interpretation=interpretation,
                rewrites=rewrites or [],
                warnings=warnings or [],
                pipeline_trace=pipeline_trace or {},
                error=error,
            )
        )
        if results_to_save:
            await transaction_repo.save_turn_results(asst_turn_id, results_to_save)

        await transaction_repo.update_conversation_state(
            conversation_id=conv_id,
            last_result_turn_id=asst_turn_id if results_to_save else None,
            update_last_result=bool(results_to_save),
            pending_action=pending_action,
            clear_pending=clear_pending,
            carried_filters=None if error else filters,
            resolved_entities=resolved_entities,
        )
        if pii is not None:
            await vault.save_tokenizer(conv_id, pii, connection=transaction_repo.connection)

    for m in llm_metas:
        try:
            await repo.log_token_usage(
                conversation_id=conv_id,
                turn_id=asst_turn_id,
                user_id=user_id,
                call_name=m.call_name,
                model=m.model,
                prompt_version=m.prompt_version,
                prompt_tokens=m.prompt_tokens,
                completion_tokens=m.completion_tokens,
                total_tokens=m.total_tokens,
                cost_usd=m.cost_usd,
            )
        except Exception:
            logger.warning("Could not record token usage for turn %s", asst_turn_id, exc_info=True)
