"""
Main NL2SQL Pipeline State Machine (Section 2).
"""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import BackgroundTasks, HTTPException
from pydantic import BaseModel, Field

from app.answer.composer import compose_answer
from app.catalog.linking import link_spans, record_learned_confirmation
from app.catalog.models import BuiltPrompt
from app.catalog.prompt_builder import build_schema_prompt
from app.catalog.retrieval import (
    _ensure_cache_loaded,
    fetch_top_golden_examples,
    retrieve_schema,
)
from app.catalog.snapshot import get_catalog_version
from app.conversation.intent import classify_intent, make_query_clarification
from app.conversation.models import PendingAction, PendingOption, Turn
from app.conversation.patient_resolver import resolve_patients_before_sql
from app.conversation.repo import ConversationRepo
from app.core.auth import CurrentUser
from app.core.config import settings
from app.core.errors import PipelineError, RepairExhausted
from app.core.rate_limit import rate_limiter
from app.export.jobs import create_export_job, run_export_job_task
from app.llm.client import LLMCallMeta
from app.llm.schemas import CarriedFilters, SQLQueryItem
from app.pii.vault import PIIVaultStore
from app.sql.clinical_plan import (
    DiagnosisQueryPlan,
    PatientQueryPlan,
    VisitQueryPlan,
    parse_diagnosis_plan,
    parse_patient_plan,
    parse_visit_plan,
)
from app.sql.complexity import is_complex_question
from app.sql.executor import ExecutedQueryResult, guard_repair_execute_verify
from app.sql.generator import (
    generate_sql_structured,
    plan_complex_question,
    prune_schema_candidates,
)

logger = logging.getLogger("sql_chatbot.pipeline")


class ChatRequest(BaseModel):
    conversation_id: uuid.UUID | None = None
    message: str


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


_known_names_cache: tuple[str, set[str]] = ("", set())


async def _get_known_names(catalog_ver: str, patient_root: str) -> set[str]:
    global _known_names_cache
    if _known_names_cache[0] == catalog_ver and _known_names_cache[1]:
        return _known_names_cache[1]
    from app.core.db import get_pool, get_readonly_pool
    names: set[str] = set()
    try:
        root_base = patient_root.split(".")[-1].lower()
        cat_pool = await get_pool()
        async with cat_pool.acquire() as cat_conn:
            t_meta = await cat_conn.fetchrow(
                "SELECT schema_name, is_active_col FROM chatbot.catalog_tables WHERE table_name = $1 LIMIT 1;",
                root_base,
            )
            name_cols = await cat_conn.fetch(
                "SELECT column_name FROM chatbot.catalog_columns WHERE table_name = $1 AND role = 'name_part';",
                root_base,
            )
        cols = [str(r["column_name"]) for r in name_cols]
        if not cols:
            return names
        schema_name = str(t_meta["schema_name"]) if t_meta else "public"
        tbl = f"{schema_name}.{root_base}" if "." not in patient_root else patient_root
        where_sql = "WHERE is_active = TRUE" if (t_meta and t_meta["is_active_col"]) else ""
        ro_pool = await get_readonly_pool()
        async with ro_pool.acquire() as ro_conn:
            rows = await ro_conn.fetch(f"SELECT {', '.join(cols)} FROM {tbl} {where_sql};")
        for r in rows:
            for col in cols:
                v = (r[col] or "").strip().lower()
                if len(v) >= 2:
                    names.add(v)
        if names:
            _known_names_cache = (catalog_ver, names)
    except Exception as exc:
        logger.warning("Failed to load known patient names: %s", exc, exc_info=True)
    return names


async def run_chat_pipeline(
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
    safe_message = req.message
    snapshot_ver = ""
    user_turn_id = uuid.uuid4()
    asst_turn_id = uuid.uuid4()

    try:
        state = await repo.get_or_create_conversation(
            conversation_id=req.conversation_id,
            user_id=user.user_id,
            role=user.role,
            title=req.message[:80],
        )
        cache = await _ensure_cache_loaded()
        extra_non_names = set(cache.synonyms.keys())
        snapshot_ver = await get_catalog_version()
        known_names = await _get_known_names(snapshot_ver, cache.patient_root)
        pii = await vault.load_tokenizer(state.id, known_names=known_names, extra_non_name_words=extra_non_names)
        safe_message = pii.tokenize_text(req.message)

        return await _run_chat_pipeline_inner(
            req=req,
            user=user,
            background_tasks=background_tasks,
            t_start=t_start,
            repo=repo,
            vault=vault,
            state=state,
            cache=cache,
            snapshot_ver=snapshot_ver,
            pii=pii,
            safe_message=safe_message,
            user_turn_id=user_turn_id,
            asst_turn_id=asst_turn_id,
        )
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Unexpected error in run_chat_pipeline: %s", exc)
        err_msg = "Something went wrong, please retry."
        conv_id = state.id if state is not None else (req.conversation_id or uuid.uuid4())
        if state is not None:
            try:
                await _persist_turns(
                    repo, vault, pii, conv_id, user_turn_id, asst_turn_id,
                    safe_message, "error", safe_message, err_msg, [], CarriedFilters(),
                    {}, [], snapshot_ver, t_start, user.user_id,
                    clear_pending=True, error=str(exc)[:500],
                )
            except Exception:
                logger.exception("Failed to persist error turn for conversation %s", conv_id)
        return ChatResponse(
            conversation_id=conv_id,
            turn_id=asst_turn_id,
            status="error",
            reason_code="internal_error",
            question=req.message,
            answer=err_msg,
            elapsed_ms=int((time.perf_counter() - t_start) * 1000),
        )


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
) -> ChatResponse:
    step_timings: dict[str, int] = {}
    llm_metas: list[LLMCallMeta] = []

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
            parse_patient_plan(safe_message, previous_patient)
            or parse_visit_plan(safe_message, previous_visit)
            or parse_diagnosis_plan(safe_message)
        )
    source = cache.tables.get(plan.table_name) if plan else None
    item = plan.compile(source) if plan and source else None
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

    # 2 & 3. Intent + Noise + Normalization step
    t0 = time.perf_counter()
    intent_res, resolved_opt, intent_meta, noise_rep = await classify_intent(
        safe_message=safe_message,
        state=state,
        raw_token_values=pii.token_to_val,
        catalog_version=snapshot_ver,
    )
    if intent_meta:
        llm_metas.append(intent_meta)
    step_timings["intent_ms"] = int((time.perf_counter() - t0) * 1000)

    standalone_q = intent_res.standalone_question or safe_message
    norm_q = intent_res.normalized_question or standalone_q
    effective_q = norm_q
    filters = intent_res.carried_filters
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

    # 5. Deterministic patient resolution
    t0 = time.perf_counter()
    resolved_block: str | None = None
    if resolved_opt and "patient_id" in resolved_opt.meta:
        pid = int(resolved_opt.meta["patient_id"])
        resolved_block = f"RESOLVED PATIENTS: {resolved_opt.value} (id={pid})"
        filters.patient_id = pid
        filters.patient_reg = resolved_opt.value
    else:
        pat_res = await resolve_patients_before_sql(pii, safe_message)
        if not pat_res.resolved_block and not pat_res.clarification_message and effective_q != safe_message:
            pat_res = await resolve_patients_before_sql(pii, effective_q)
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
        elif not resolved_block and intent_res.intent == "follow_up" and state.carried_filters.patient_id:
            reg = state.carried_filters.patient_reg or str(state.carried_filters.patient_id)
            resolved_block = f"RESOLVED PATIENTS: {reg} (id={state.carried_filters.patient_id})"
            filters.patient_id = state.carried_filters.patient_id
            filters.patient_reg = state.carried_filters.patient_reg
            if not filters.clinic and state.carried_filters.clinic:
                filters.clinic = state.carried_filters.clinic
    step_timings["patient_ms"] = int((time.perf_counter() - t0) * 1000)

    # 5b. Unified Entity & Schema-Term Linking (B1-B3: fail-open before SQL)
    unknown_or_near = []
    if noise_rep:
        unknown_or_near = list(noise_rep.unknown_tokens) + [r for r, _ in noise_rep.near_known_tokens]
    link_out = await link_spans(
        spans=intent_res.spans,
        unknown_or_near_tokens=unknown_or_near,
        catalog_version=snapshot_ver,
    )
    pipeline_trace: dict[str, Any] = {
        "noise": {
            "score": noise_rep.noise_score if noise_rep else 0.0,
            "is_noisy": noise_rep.is_noisy if noise_rep else False,
        },
        "linking": link_out.trace,
        "vector_disabled": link_out.vector_disabled,
    }

    if link_out.status == "ambiguous":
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
    interpretation_str = None
    if link_out.resolved_values or norm_q.lower() != safe_message.lower():
        matches_desc = ", ".join(f"{lk.resolved_value} (matched from '{lk.raw}')" for lk in link_out.resolved_values)
        interpretation_str = f"Interpreted as: {pii.detokenize_text(norm_q)}" + (f" [{matches_desc}]" if matches_desc else "")

    # 6. Hybrid Schema Retrieval using normalized + raw question + linked evidence (A5, B5)
    t0 = time.perf_counter()
    retrieval = await retrieve_schema(
        effective_q,
        carried_filters=filters,
        raw_question=f"{safe_message} {clarification_question_ref}".strip(),
        extra_evidence_tables=linked_tables,
    )
    step_timings["retrieval_ms"] = int((time.perf_counter() - t0) * 1000)
    pipeline_trace["retrieval"] = {
        "tables": [{"table": rt.table.table_name, "row_count": rt.table.row_count} for rt in retrieval.tables],
        "confidence": retrieval.confidence,
        "needs_clarification": retrieval.needs_clarification,
    }

    # B3: Stop before SQL ONLY when retrieval confidence is below threshold AND every substantive span is unresolved
    all_unresolved = bool(link_out.unresolved_terms) and not link_out.resolved_values and not link_out.schema_concepts
    if retrieval.needs_clarification and not link_out.group_terms and (not intent_res.spans or all_unresolved):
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

    from app.catalog.retrieval import detect_explicit_scope, detect_record_scope, get_scoped_tables
    _clinic_or_scope_explicit = detect_explicit_scope(f"{effective_q} {safe_message}", cache, filters)
    _record_scope = detect_record_scope(f"{effective_q} {safe_message}")

    # The pruner chooses candidate endpoints. The backend restores their join paths.
    scoped_tables = get_scoped_tables(cache)
    retrieval, pruner_meta = await prune_schema_candidates(
        original_question=f"{safe_message} {clarification_question_ref}".strip(),
        normalized_question=effective_q,
        retrieval=retrieval,
        max_tables=8,
        fks=cache.fks,
        patient_root=cache.patient_root,
        catalog_tables={
            name: table for name, table in cache.tables.items()
            if scoped_tables is None or name in scoped_tables
        },
    )
    if pruner_meta:
        llm_metas.append(pruner_meta)

    # Task 4: Fetch top-3 semantically closest verified golden SQL examples
    top_golden = []
    if (settings.openai_api_key or "").strip():
        try:
            from app.llm.client import llm_client
            q_emb_ex = await asyncio.wait_for(llm_client.embed_text_cached(effective_q), timeout=2.5)
            top_golden = await fetch_top_golden_examples(q_emb_ex, limit=3)
        except Exception:
            top_golden = []

    group_terms = [
        (concept, [(candidate.target_table, candidate.target_column, candidate.value) for candidate in candidates])
        for concept, candidates in link_out.group_terms
    ]
    built_prompt = build_schema_prompt(
        effective_q,
        retrieval,
        resolved_values=resolved_values_lines,
        unresolved_terms=unresolved_terms_lines,
        base_to_views=cache.base_to_views,
        clinic_or_scope_explicit=_clinic_or_scope_explicit,
        record_scope=_record_scope,
        group_terms=group_terms,
    )

    pipeline_trace["schema_context"] = {
        "tables": built_prompt.included_tables,
        "tokens": built_prompt.token_count,
        "dropped_for_budget": built_prompt.dropped_for_budget,
    }

    # 7 & 8. SQL Generation + Guard/Repair/Execute/Verify wrapped in B4 error boundary
    exec_results: list[ExecutedQueryResult] = []
    query_items: list[tuple[SQLQueryItem, Any, str]] = []
    incomplete_parts: list[str] = []
    failed_parts: list[str] = []
    is_complex = (
        not clarification_question_ref and not group_terms
        and intent_res.parts > 1
        and is_complex_question(effective_q, retrieval, intent_parts=intent_res.parts)
    )
    try:
        t0 = time.perf_counter()
        if is_complex:
            plan, p_meta = await plan_complex_question(effective_q, built_prompt)
            llm_metas.append(p_meta)

            is_complex = bool(plan.sub_questions) and not any(sq.depends_on for sq in plan.sub_questions)

        if is_complex:
            async def _gen_sub(sq_text: str):
                sub_ret = await retrieve_schema(sq_text, carried_filters=filters)
                sub_prompt = build_schema_prompt(
                    sq_text, sub_ret,
                    resolved_values=resolved_values_lines,
                    unresolved_terms=unresolved_terms_lines,
                    base_to_views=cache.base_to_views,
                    clinic_or_scope_explicit=_clinic_or_scope_explicit,
                    record_scope=detect_record_scope(sq_text) or _record_scope,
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
                    logger.warning("Could not generate SQL for a planned part", exc_info=sub_result)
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
        if not is_complex or (not query_items and incomplete_parts):
            incomplete_parts.clear()
            gen_res, g_meta, _ = await generate_sql_structured(
                standalone_question=effective_q,
                built_prompt=built_prompt,
                carried_filters=filters,
                resolved_block=resolved_block,
                snapshot_version=snapshot_ver,
                raw_question=safe_message,
                golden_examples=top_golden,
                clarification_answers=clarification_answers,
                clarification_question_ref=clarification_question_ref,
            )
            if g_meta:
                llm_metas.append(g_meta)
            if gen_res.status == "needs_clarification" and (group_terms or clarification_question_ref):
                gen_res, retry_meta, _ = await generate_sql_structured(
                    standalone_question=effective_q,
                    built_prompt=built_prompt,
                    carried_filters=filters,
                    resolved_block=resolved_block,
                    snapshot_version=snapshot_ver,
                    raw_question=safe_message,
                    golden_examples=top_golden,
                    clarification_answers=clarification_answers,
                    clarification_question_ref=clarification_question_ref,
                    extra_instruction=(
                        "Make one final attempt using the user's complete request and the catalog. "
                        "Retain all requested conditions and their conjunction. Use the entire requested group. "
                        "Return SQL only when the catalog grounds all conditions. If a required mapping is missing, "
                        "return out_of_scope and name the specific unsupported concept in coverage_explanation. "
                        "Do not ask another question."
                    ),
                    use_cache=False,
                )
                if retry_meta:
                    llm_metas.append(retry_meta)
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
            for qi in gen_res.queries:
                query_items.append((qi, built_prompt, effective_q))
        step_timings["sql_gen_ms"] = int((time.perf_counter() - t0) * 1000)

        t0 = time.perf_counter()
        count_target = intent_res.count_target if not is_complex and len(query_items) == 1 else None
        for qi, bp, sq_text in query_items:
            try:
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
                        base_to_views=cache.base_to_views,
                        view_sources=cache.view_sources,
                        unresolved_terms=link_out.unresolved_terms,
                        record_scope=_record_scope,
                        catalog_fks=cache.fks,
                    )
                except RepairExhausted:
                    # B4: ONE safe-mode regeneration with context restricted to unified views + lookup tables
                    safe_ret_tables = [
                        rt for rt in retrieval.tables
                        if rt.table.kind in ("view", "master", "lookup", "patient_root")
                    ]
                    if not safe_ret_tables:
                        raise
                    safe_ret = retrieval.model_copy(update={"tables": safe_ret_tables})
                    safe_bp = build_schema_prompt(
                        sq_text, safe_ret, resolved_values=resolved_values_lines, group_terms=group_terms,
                    )
                    regen_res, regen_meta, _ = await generate_sql_structured(
                        standalone_question=sq_text,
                        built_prompt=safe_bp,
                        carried_filters=filters,
                        resolved_block=resolved_block,
                        snapshot_version=snapshot_ver,
                        use_cache=False,
                    )
                    if regen_meta:
                        llm_metas.append(regen_meta)
                    if regen_res.status != "ok" or not regen_res.queries:
                        raise
                    er = await guard_repair_execute_verify(
                        query_item=regen_res.queries[0],
                        standalone_question=sq_text,
                        built_prompt=safe_bp,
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
                        base_to_views=cache.base_to_views,
                        view_sources=cache.view_sources,
                        unresolved_terms=link_out.unresolved_terms,
                        record_scope=_record_scope,
                        catalog_fks=cache.fks,
                    )
                llm_metas.extend(er.repair_metas)
                exec_results.append(er)
            except PipelineError as exc:
                if not is_complex:
                    raise
                failed_parts.append(f"{sq_text} ({exc.user_message})")
        step_timings["exec_ms"] = int((time.perf_counter() - t0) * 1000)
    except PipelineError as pe:
        pipeline_trace["error"] = {"reason_code": pe.reason_code, "detail": pe.detail}
        sugg = ["Try rephrasing with a specific condition or clinic", "Show active patient counts"]
        await _persist_turns(
            repo, vault, pii, state.id, user_turn_id, asst_turn_id,
            safe_message, intent_res.intent, standalone_q, pe.user_message, [], filters,
            step_timings, llm_metas, snapshot_ver, t_start, user.user_id,
            clear_pending=True, pipeline_trace=pipeline_trace, error=f"{pe.reason_code}: {pe.detail}",
        )
        return ChatResponse(
            conversation_id=state.id,
            turn_id=asst_turn_id,
            status="could_not_answer",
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

    return ChatResponse(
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
