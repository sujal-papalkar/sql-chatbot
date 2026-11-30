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

from app.catalog.models import BuiltPrompt, CatalogExample, RetrievalResult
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
    ) -> str:
        payload = json.dumps(
            {
                "sv": snapshot_version,
                "pv": PROMPT_VERSION,
                "q": standalone_question.strip().lower(),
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
) -> tuple[RetrievalResult, LLMCallMeta | None]:
    """Use gpt-4o-mini to prune top-20 candidate tables down to <=8 essential tables/views."""
    if len(retrieval.tables) <= max_tables:
        return retrieval, None
    cand_lines = []
    for rt in retrieval.tables:
        t = rt.table
        cols = ", ".join(c.column_name for c in t.columns[:12] if not c.is_sensitive)
        cand_lines.append(f"- {t.table_name} ({t.kind}, {t.domain}): {t.description[:220]} [cols: {cols}]")
    user_prompt = (
        f"Original Doctor Question: {original_question}\n"
        f"Interpreted Clinical Intent: {normalized_question}\n\n"
        f"Candidate Tables/Views ({len(retrieval.tables)}):\n" + "\n".join(cand_lines)
    )
    try:
        out, meta = await llm_client.parse_structured(
            task="intent",
            system_prompt=SCHEMA_PRUNER_SYSTEM_PROMPT,
            user_prompt=user_prompt,
            response_model=SchemaPrunerOutput,
            temperature=0.0,
            max_tokens=300,
        )
        wanted = {s.split(".")[-1].strip().lower() for s in out.selected_tables if s}
        pruned = [rt for rt in retrieval.tables if rt.table.table_name.lower() in wanted][:max_tables]
        if pruned:
            return retrieval.model_copy(update={"tables": pruned}), meta
    except Exception:
        pass
    return retrieval.model_copy(update={"tables": retrieval.tables[:max_tables]}), None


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
) -> tuple[SQLGenerationResult, LLMCallMeta | None, bool]:
    cache_key = sql_lru_cache.make_key(snapshot_version, standalone_question, carried_filters, resolved_block)
    if not extra_instruction:
        cached = sql_lru_cache.get(cache_key)
        if cached is not None:
            return cached, None, True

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
    user_prompt = (
        f"SCHEMA CONTEXT:\n{built_prompt.schema_text}"
        f"{golden_block}\n\n"
        f"{orig_line}"
        f"Interpreted Clinical Intent: {standalone_question}"
        f"{filter_note}"
        f"{resolved_note}"
        f"{extra_note}"
    )

    res, meta = await llm_client.parse_structured(
        task="sql",
        system_prompt=SQL_SYSTEM_PROMPT,
        user_prompt=user_prompt,
        response_model=SQLGenerationResult,
        temperature=0.0,
        max_tokens=1200,
    )
    if res.status == "ok" and res.queries:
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
