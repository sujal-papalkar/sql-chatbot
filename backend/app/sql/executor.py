"""
SQL Guard -> Repair (max 2) -> Read-only Execute -> Rule-based Verifier.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from app.catalog.models import BuiltPrompt, CatalogTable
from app.core.db import run_readonly_query
from app.core.errors import ExecutionFailed, GuardRejected, QueryTimeout, RepairExhausted
from app.llm.client import LLMCallMeta
from app.llm.schemas import SQLQueryItem
from app.pii.guard import PIITokenizer
from app.sql.guard import SQLGuardError, validate_and_rewrite_sql
from app.sql.repair import repair_sql
from app.sql.verifier import verify_result

logger = logging.getLogger("sql_chatbot.sql.executor")


@dataclass
class ExecutedQueryResult:
    title: str
    sql: str
    counts: str
    columns: list[str]
    rows: list[dict[str, Any]]
    truncated: bool = False
    exact_count: int | None = None
    auto_corrected_note: str | None = None
    not_found_message: str | None = None
    warnings: list[str] = field(default_factory=list)
    rewrites: list[str] = field(default_factory=list)
    repair_metas: list[LLMCallMeta] = field(default_factory=list)


async def guard_repair_execute_verify(
    *,
    query_item: SQLQueryItem,
    standalone_question: str,
    built_prompt: BuiltPrompt,
    pii: PIITokenizer,
    role: str,
    catalog_tables: dict[str, CatalogTable],
    one_to_many_tables: set[str],
    security_tables: set[str],
    allowed_clinic_ids: list[int] | None = None,
    patient_root: str = "",
    include_inactive: bool = False,
    include_missing: bool = False,
    clinic_or_scope_explicit: bool = True,
    count_target_override: str | None = None,
    base_to_views: dict[str, list[str]] | None = None,
    view_sources: dict[str, set[str]] | None = None,
    unresolved_terms: list[tuple[str, list[Any]]] | None = None,
    record_scope: str | None = None,
    catalog_fks: list[Any] | None = None,
    allow_repair: bool = True,
) -> ExecutedQueryResult:
    current_sql = pii.detokenize_sql(query_item.sql)
    repair_metas: list[LLMCallMeta] = []
    last_err: Exception | None = None
    eff_counts = count_target_override or query_item.counts

    max_attempts = 3 if allow_repair else 1
    for attempt in range(max_attempts):
        rewrites: list[str] = []
        try:
            safe_sql = validate_and_rewrite_sql(
                current_sql,
                role=role,
                catalog_tables=catalog_tables,
                one_to_many_tables=one_to_many_tables,
                security_tables=security_tables,
                counts_mode=eff_counts,
                allowed_clinic_ids=allowed_clinic_ids,
                patient_root=patient_root,
                include_inactive=include_inactive,
                include_missing=include_missing,
                clinic_or_scope_explicit=clinic_or_scope_explicit,
                base_to_views=base_to_views,
                view_sources=view_sources,
                record_scope=record_scope,
                standalone_question=standalone_question,
                catalog_fks=catalog_fks,
                rewrites_out=rewrites,
            )
            if rewrites:
                logger.info("Guard rewrites (%s): %s | SQL: %s", rewrites, safe_sql[:220])
            cols, rows = await run_readonly_query(safe_sql)
            verified = verify_result(
                sql=safe_sql,
                columns=cols,
                rows=rows,
                counts_mode=eff_counts,
                catalog_tables=catalog_tables,
                unresolved_terms=unresolved_terms,
                view_sources=view_sources,
                clinic_or_scope_explicit=clinic_or_scope_explicit,
                record_scope=record_scope,
            )
            return ExecutedQueryResult(
                title=query_item.title,
                sql=verified.final_sql,
                counts=eff_counts,
                columns=verified.columns,
                rows=verified.rows,
                truncated=verified.truncated,
                exact_count=verified.exact_count,
                auto_corrected_note=verified.auto_corrected_note,
                not_found_message=verified.not_found_message,
                warnings=verified.warnings,
                rewrites=rewrites,
                repair_metas=repair_metas,
            )
        except TimeoutError as exc:
            raise QueryTimeout(str(exc)) from exc
        except Exception as exc:
            last_err = exc
            if attempt + 1 < max_attempts:
                rep, meta = await repair_sql(
                    standalone_question=standalone_question,
                    failed_sql=current_sql,
                    error_message=str(exc),
                    built_prompt=built_prompt,
                )
                repair_metas.append(meta)
                current_sql = pii.detokenize_sql(rep.sql)
            else:
                if isinstance(exc, SQLGuardError):
                    raise GuardRejected(str(exc)) from exc
                raise RepairExhausted(str(exc)) from exc

    raise ExecutionFailed(str(last_err))
