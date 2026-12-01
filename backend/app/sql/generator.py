"""
SQL Writer (LLM call #2) and optional Planner (LLM call #3) with structured Pydantic outputs
and LRU in-process SQL cache keyed by (snapshot_version, prompt_version, standalone_question, filters_hash).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
from collections import OrderedDict
from typing import Any

from app.catalog.joins import METADATA_FK_COLUMNS, select_join_context
from app.catalog.models import BuiltPrompt, CatalogExample, CatalogFK, CatalogTable, RetrievalResult, RetrievedTable
from app.core.config import settings
from app.llm.client import LLMCallMeta, llm_client
from app.llm.prompts import (
    PLANNER_SYSTEM_PROMPT,
    PROMPT_VERSION,
    SCHEMA_PRUNER_SYSTEM_PROMPT,
    SQL_SYSTEM_PROMPT,
)
from app.llm.schemas import (
    CarriedFilters,
    PlannerOutput,
    SQLGenerationResult,
    SchemaPrunerOutput,
)


class LRUSQLCache:
    def __init__(self, max_size: int = 500):
        self._max_size = max_size
        self._data: OrderedDict[str, SQLGenerationResult] = OrderedDict()

    def make_key(
        self,
        snapshot_version: str,
        standalone_question: str,
        carried_filters: CarriedFilters,
        resolved_block: str | None,
        generation_context: str = "",
    ) -> str:
        payload = json.dumps(
            {
                "sv": snapshot_version,
                "pv": PROMPT_VERSION,
                "q": standalone_question.strip(),
                "context": generation_context,
                "f": carried_filters.model_dump(),
                "r": resolved_block or "",
            },
            sort_keys=True,
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def get(self, key: str) -> SQLGenerationResult | None:
        if key in self._data:
            self._data.move_to_end(key)
            return self._data[key]
        return None

    def set(self, key: str, value: SQLGenerationResult) -> None:
        self._data[key] = value
        self._data.move_to_end(key)
        while len(self._data) > self._max_size:
            self._data.popitem(last=False)

    def clear(self) -> None:
        self._data.clear()


sql_lru_cache = LRUSQLCache(max_size=settings.sql_cache_size)


async def prune_schema_candidates(
    *,
    original_question: str,
    normalized_question: str,
    retrieval: RetrievalResult,
    max_tables: int = 8,
    fks: list[CatalogFK] | None = None,
    patient_root: str = "",
    catalog_tables: dict[str, CatalogTable] | None = None,
) -> tuple[RetrievalResult, LLMCallMeta | None]:
    """Use gpt-4o-mini to prune top-20 candidate tables down to <=8 essential tables/views."""
    if len(retrieval.tables) <= max_tables:
        return retrieval, None
    cand_lines = []
    for rt in retrieval.tables:
        t = rt.table
        cols = ", ".join(c.column_name for c in t.columns[:12] if not c.is_sensitive)
        row_tag = f" [EMPTY: 0 rows]" if t.row_count == 0 else (f" [rows: {t.row_count}]" if t.row_count is not None else "")
        cand_lines.append(f"- {t.table_name} ({t.kind}, {t.domain}{row_tag}): {t.description[:220]} [cols: {cols}]")
    user_prompt = (
        f"Original Doctor Question: {original_question}\n"
        f"Interpreted Clinical Intent: {normalized_question}\n\n"
        f"Candidate Tables/Views ({len(retrieval.tables)}):\n" + "\n".join(cand_lines)
    )
    by_name = {rt.table.table_name: rt for rt in retrieval.tables}
    eligible_catalog = {
        name: table for name, table in (catalog_tables or {}).items()
        if table.kind != "security"
    }
    eligible_catalog.update({name: rt.table for name, rt in by_name.items()})
    meta = None
    wanted: set[str] = set()
    try:
        out, meta = await llm_client.parse_structured(
            task="intent",
            system_prompt=SCHEMA_PRUNER_SYSTEM_PROMPT,
            user_prompt=user_prompt,
            response_model=SchemaPrunerOutput,
            temperature=0.0,
            max_tokens=300,
        )
        wanted = {name.split(".")[-1].strip().lower() for name in out.selected_tables}
    except Exception:
        pass

    ranked = [name for name in by_name if name in wanted][:max_tables]
    if not ranked:
        ranked = list(by_name)[:max_tables]
    if fks is None:
        return retrieval.model_copy(update={"tables": [by_name[name] for name in ranked]}), meta

    facts = {name for name in ranked if by_name[name].table.kind == "table"}
    lookups = list(dict.fromkeys(
        fk.dst_table for fk in fks
        if fk.src_table in facts
        and fk.src_column.lower() not in METADATA_FK_COLUMNS
        and fk.dst_table in eligible_catalog
        and eligible_catalog[fk.dst_table].kind in ("lookup", "master")
    ))
    names, instructions, clauses = select_join_context(
        ranked + lookups,
        fks,
        allowed_tables=set(eligible_catalog),
        patient_root=patient_root,
        view_names={name for name, table in eligible_catalog.items() if table.kind == "view"},
        limit=max(max_tables, len(retrieval.tables)),
    )
    tables = [
        by_name[name] if name in by_name else RetrievedTable(
            table=eligible_catalog[name], score=0.01, evidence=["fk_bridge"],
        )
        for name in names
    ]
    return retrieval.model_copy(update={
        "tables": tables, "join_instructions": instructions, "join_sql_clauses": clauses,
    }), meta


async def generate_sql_structured(
    *,
    standalone_question: str,
    built_prompt: BuiltPrompt,
    carried_filters: CarriedFilters,
    resolved_block: str | None = None,
    snapshot_version: str = "unbuilt",
    extra_instruction: str = "",
    raw_question: str = "",
    golden_examples: list[CatalogExample] | None = None,
    clarification_answers: dict[str, str] | None = None,
    clarification_question_ref: str = "",
    use_cache: bool = True,
) -> tuple[SQLGenerationResult, LLMCallMeta | None, bool]:
    filter_note = ""
    if carried_filters.include_inactive:
        filter_note += "\nFILTER: include_inactive = TRUE (do NOT filter out inactive/deleted records)."
    if carried_filters.clinic:
        filter_note += f"\nFILTER: clinic = {carried_filters.clinic}."
    if carried_filters.gender:
        filter_note += f"\nFILTER: gender = {carried_filters.gender}."
    if carried_filters.city:
        filter_note += f"\nFILTER: city = {carried_filters.city}."
    if carried_filters.date_range:
        filter_note += f"\nFILTER: date_range = {carried_filters.date_range}."

    golden_block = ""
    if golden_examples:
        g_lines = [f"  Q: {ex.question}\n  SQL: {ex.sql}" for ex in golden_examples[:3]]
        golden_block = "\n\nTOP GOLDEN REFERENCE EXAMPLES:\n" + "\n".join(g_lines)

    resolved_note = f"\n{resolved_block}" if resolved_block else ""
    extra_note = f"\nINSTRUCTION: {extra_instruction}" if extra_instruction else ""
    orig_line = f"Original Doctor Question: {raw_question}\n" if raw_question else ""
    confirmed_note = (
        "\nConfirmed query decisions: " + json.dumps(clarification_answers, ensure_ascii=False, sort_keys=True)
        if clarification_answers else ""
    )
    previous_request = (
        "\nRequest before clarification (preserve its criteria unless explicitly revised): "
        + json.dumps(clarification_question_ref, ensure_ascii=False)
        if clarification_question_ref else ""
    )
    user_prompt = (
        f"SCHEMA CONTEXT:\n{built_prompt.schema_text}"
        f"{golden_block}\n\n"
        f"{orig_line}"
        f"Interpreted Clinical Intent: {standalone_question}"
        f"{filter_note}"
        f"{confirmed_note}"
        f"{previous_request}"
        f"{resolved_note}"
        f"{extra_note}"
    )

    cache_key = sql_lru_cache.make_key(
        snapshot_version, standalone_question, carried_filters, resolved_block, user_prompt,
    )
    if use_cache and not extra_instruction:
        cached = sql_lru_cache.get(cache_key)
        if cached is not None:
            return cached, None, True

    res, meta = await llm_client.parse_structured(
        task="sql",
        system_prompt=SQL_SYSTEM_PROMPT,
        user_prompt=user_prompt,
        response_model=SQLGenerationResult,
        temperature=0.0,
        max_tokens=1200,
    )
    if use_cache and not extra_instruction and res.status == "ok" and res.queries:
        sql_lru_cache.set(cache_key, res)
    return res, meta, False


async def plan_complex_question(
    standalone_question: str,
    built_prompt: BuiltPrompt,
) -> tuple[PlannerOutput, LLMCallMeta]:
    user_prompt = (
        f"AVAILABLE SCHEMA SUMMARY:\n{built_prompt.schema_text[:2500]}\n\n"
        f"COMPLEX QUESTION: {standalone_question}"
    )
    return await llm_client.parse_structured(
        task="planner",
        system_prompt=PLANNER_SYSTEM_PROMPT,
        user_prompt=user_prompt,
        response_model=PlannerOutput,
        temperature=0.0,
        max_tokens=600,
    )
