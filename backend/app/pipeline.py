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
from app.catalog.prompt_builder import build_schema_prompt
from app.catalog.retrieval import (
    _ensure_cache_loaded,
    fetch_top_golden_examples,
    retrieve_schema,
)
from app.catalog.snapshot import get_catalog_version
from app.conversation.intent import classify_intent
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
    turn_idx = 0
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
        turn_idx = await repo.next_turn_idx(state.id)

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
            turn_idx=turn_idx,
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
                    repo, vault, pii, conv_id, turn_idx, user_turn_id, asst_turn_id,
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
    turn_idx: int,
    user_turn_id: uuid.UUID,
    asst_turn_id: uuid.UUID,
) -> ChatResponse:
    step_timings: dict[str, int] = {}
    llm_metas: list[LLMCallMeta] = []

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
                repo, vault, pii, state.id, turn_idx, user_turn_id, asst_turn_id,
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
            repo, vault, pii, state.id, turn_idx, user_turn_id, asst_turn_id,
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
            repo, vault, pii, state.id, turn_idx, user_turn_id, asst_turn_id,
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
                repo, vault, pii, state.id, turn_idx, user_turn_id, asst_turn_id,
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
            repo, vault, pii, state.id, turn_idx, user_turn_id, asst_turn_id,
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
        raw_question=safe_message,
        extra_evidence_tables=linked_tables,
    )
    step_timings["retrieval_ms"] = int((time.perf_counter() - t0) * 1000)
    pipeline_trace["retrieval"] = {
        "tables": [rt.table.table_name for rt in retrieval.tables],
        "confidence": retrieval.confidence,
        "needs_clarification": retrieval.needs_clarification,
    }

    # B3: Stop before SQL ONLY when retrieval confidence is below threshold AND every substantive span is unresolved
    all_unresolved = bool(link_out.unresolved_terms) and not link_out.resolved_values and not link_out.schema_concepts
    if retrieval.needs_clarification and (not intent_res.spans or all_unresolved):
        opts = [PendingOption(label=o, value=o) for o in retrieval.clarification_options]
        pending = PendingAction(
            type="clarify_table",
            options=opts,
            question_ref=standalone_q,
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
        )
        msg = "Could you clarify which clinical area you want to query?\n" + "\n".join(f"- {o}" for o in retrieval.clarification_options)
        await _persist_turns(
            repo, vault, pii, state.id, turn_idx, user_turn_id, asst_turn_id,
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
            follow_up_question=retrieval.clarification_options[0],
            elapsed_ms=int((time.perf_counter() - t_start) * 1000),
        )

    from app.catalog.retrieval import detect_explicit_scope, detect_record_scope
    _clinic_or_scope_explicit = detect_explicit_scope(f"{effective_q} {safe_message}", cache, filters)
    _record_scope = detect_record_scope(f"{effective_q} {safe_message}")

    # Task 3: LLM Schema Pruner (top-20 RRF candidates -> <=8 essential tables/views)
    retrieval, pruner_meta = await prune_schema_candidates(
        original_question=safe_message,
        normalized_question=effective_q,
        retrieval=retrieval,
        max_tables=8,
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

    built_prompt = build_schema_prompt(
        effective_q,
        retrieval,
        resolved_values=resolved_values_lines,
        unresolved_terms=unresolved_terms_lines,
        base_to_views=cache.base_to_views,
        clinic_or_scope_explicit=_clinic_or_scope_explicit,
        record_scope=_record_scope,
    )

    # 7 & 8. SQL Generation + Guard/Repair/Execute/Verify wrapped in B4 error boundary
    exec_results: list[ExecutedQueryResult] = []
    query_items: list[tuple[SQLQueryItem, Any, str]] = []
    try:
        t0 = time.perf_counter()
        if is_complex_question(effective_q, retrieval, intent_parts=intent_res.parts):
            plan, p_meta = await plan_complex_question(effective_q, built_prompt)
            llm_metas.append(p_meta)

            async def _gen_sub(sq_text: str):
                sub_ret = await retrieve_schema(sq_text, carried_filters=filters)
                sub_prompt = build_schema_prompt(
                    sq_text, sub_ret,
                    base_to_views=cache.base_to_views,
                    clinic_or_scope_explicit=_clinic_or_scope_explicit,
                    record_scope=detect_record_scope(sq_text) or _record_scope,
                )
                gen, g_meta, _ = await generate_sql_structured(
                    standalone_question=sq_text,
                    built_prompt=sub_prompt,
                    carried_filters=filters,
                    resolved_block=resolved_block,
                    snapshot_version=snapshot_ver,
                )
                return gen, g_meta, sub_prompt, sq_text

            sub_results = await asyncio.gather(*[_gen_sub(sq.question) for sq in plan.sub_questions])
            for gen, g_meta, sub_p, sq_text in sub_results:
                if g_meta:
                    llm_metas.append(g_meta)
                for qi in gen.queries:
                    query_items.append((qi, sub_p, sq_text))
        else:
            gen_res, g_meta, _ = await generate_sql_structured(
                standalone_question=effective_q,
                built_prompt=built_prompt,
                carried_filters=filters,
                resolved_block=resolved_block,
                snapshot_version=snapshot_ver,
                raw_question=safe_message,
                golden_examples=top_golden,
            )
            if g_meta:
                llm_metas.append(g_meta)
            if gen_res.status == "needs_clarification" and retrieval.confidence >= 0.5 and retrieval.tables:
                gen_res_retry, g_meta_retry, _ = await generate_sql_structured(
                    standalone_question=effective_q,
                    built_prompt=built_prompt,
                    carried_filters=filters,
                    resolved_block=resolved_block,
                    snapshot_version=snapshot_ver,
                    extra_instruction="Return status=ok with your best query; default columns are display_columns; never ask which columns.",
                    raw_question=safe_message,
                    golden_examples=top_golden,
                )
                if g_meta_retry:
                    llm_metas.append(g_meta_retry)
                if gen_res_retry.status == "ok" and gen_res_retry.queries:
                    gen_res = gen_res_retry

            if gen_res.status != "ok" or not gen_res.queries:
                msg = gen_res.clarification_question or "Could you clarify what clinical data you would like to see?"
                tbl_suggestions = [
                    f"Show {rt.table.table_name.replace('_', ' ')} records"
                    for rt in retrieval.tables[:3]
                ]
                await _persist_turns(
                    repo, vault, pii, state.id, turn_idx, user_turn_id, asst_turn_id,
                    safe_message, intent_res.intent, standalone_q, msg, [], filters,
                    step_timings, llm_metas, snapshot_ver, t_start, user.user_id,
                    clear_pending=True, pipeline_trace=pipeline_trace,
                )
                return ChatResponse(
                    conversation_id=state.id,
                    turn_id=asst_turn_id,
                    question=req.message,
                    standalone_question=pii.detokenize_text(standalone_q),
                    answer=msg,
                    suggestions=tbl_suggestions,
                    follow_up_question=tbl_suggestions[0] if tbl_suggestions else None,
                    elapsed_ms=int((time.perf_counter() - t_start) * 1000),
                )
            for qi in gen_res.queries:
                query_items.append((qi, built_prompt, effective_q))
        step_timings["sql_gen_ms"] = int((time.perf_counter() - t0) * 1000)

        t0 = time.perf_counter()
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
                    count_target_override=intent_res.count_target,
                    base_to_views=cache.base_to_views,
                    view_sources=cache.view_sources,
                    unresolved_terms=link_out.unresolved_terms,
                    record_scope=_record_scope,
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
                safe_bp = build_schema_prompt(sq_text, safe_ret, resolved_values=resolved_values_lines)
                regen_res, regen_meta, _ = await generate_sql_structured(
                    standalone_question=sq_text,
                    built_prompt=safe_bp,
                    carried_filters=filters,
                    resolved_block=resolved_block,
                    snapshot_version=snapshot_ver,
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
                    count_target_override=intent_res.count_target,
                    base_to_views=cache.base_to_views,
                    view_sources=cache.view_sources,
                    unresolved_terms=link_out.unresolved_terms,
                    record_scope=_record_scope,
                )
            llm_metas.extend(er.repair_metas)
            exec_results.append(er)
        step_timings["exec_ms"] = int((time.perf_counter() - t0) * 1000)
    except PipelineError as pe:
        pipeline_trace["error"] = {"reason_code": pe.reason_code, "detail": pe.detail}
        sugg = ["Try rephrasing with a specific condition or clinic", "Show active patient counts"]
        await _persist_turns(
            repo, vault, pii, state.id, turn_idx, user_turn_id, asst_turn_id,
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
    if not_found_msg and sum(len(er.rows) for er in exec_results) == 0:
        await _persist_turns(
            repo, vault, pii, state.id, turn_idx, user_turn_id, asst_turn_id,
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

    pending_next = (
        PendingAction(
            type="offer_export",
            options=[PendingOption(label="PDF", value="pdf")],
            question_ref=standalone_q,
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
        )
        if is_large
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
        repo, vault, pii, state.id, turn_idx, user_turn_id, asst_turn_id,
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
    )


async def _persist_turns(
    repo: ConversationRepo,
    vault: PIIVaultStore,
    pii: Any,
    conv_id: uuid.UUID,
    turn_idx: int,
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
) -> None:
    pt = sum(m.prompt_tokens for m in llm_metas)
    ct = sum(m.completion_tokens for m in llm_metas)
    cost = sum((m.cost_usd or 0.0) for m in llm_metas)
    models = {m.call_name: m.model for m in llm_metas}
    latency = int((time.perf_counter() - t_start) * 1000)

    await repo.save_turn(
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
    await repo.save_turn(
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
        await repo.save_turn_results(asst_turn_id, results_to_save)

    await repo.update_conversation_state(
        conversation_id=conv_id,
        last_result_turn_id=asst_turn_id if results_to_save else None,
        update_last_result=bool(results_to_save),
        pending_action=pending_action,
        clear_pending=clear_pending,
        carried_filters=filters,
    )
    if pii is not None:
        await vault.save_tokenizer(conv_id, pii)

    for m in llm_metas:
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
