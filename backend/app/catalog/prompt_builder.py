"""
Token-budgeted schema prompt builder using tiktoken.
Never truncates silently: prunes low-relevance columns first, then low-score tables,
logs a warning, and returns dropped_for_budget metadata.
"""
from __future__ import annotations

import logging
import re

import tiktoken

from app.catalog.models import BuiltPrompt, CatalogColumn, RetrievalResult, RetrievedTable
from app.core.config import settings

logger = logging.getLogger("sql_chatbot.catalog.prompt_builder")

try:
    _ENC = tiktoken.get_encoding("cl100k_base")
except Exception:
    _ENC = None


def count_tokens(text: str) -> int:
    if _ENC is not None:
        return len(_ENC.encode(text))
    return max(1, len(text) // 4)


_ROLE_PRIORITY = {
    "identifier": 90,
    "label": 85,
    "category": 80,
    "date": 75,
    "measure": 70,
    "clinic_ref": 65,
    "other": 50,
    "audit": 20,
    "name_part": 10,
    "contact": 10,
    "address": 10,
}


def _col_relevance(col: CatalogColumn, q_words: set[str]) -> tuple[int, str]:
    cname = col.column_name.lower()
    if col.is_pk:
        base = 100
    elif col.is_fk:
        base = 95
    else:
        base = _ROLE_PRIORITY.get(col.role, 50)
    c_words = set(re.findall(r"[a-z0-9]+", f"{cname} {col.description}".lower()))
    overlap = len(q_words & c_words)
    return (base + overlap * 10, cname)


def _format_table_block(
    rt: RetrievedTable,
    cols: list[CatalogColumn],
    include_rules: bool = True,
) -> str:
    t = rt.table
    fq = t.table_name if t.schema_name == "public" else f"{t.schema_name}.{t.table_name}"
    active_tag = "[active-flag: is_active]" if t.is_active_col else ("[view: active records only — do NOT add is_active]" if t.kind == "view" else "[no is_active]")
    lines = [f"- {fq} {active_tag}: {t.description}"]

    col_strs = []
    for c in cols:
        if c.is_sensitive:
            continue
        flags = []
        if c.is_pk:
            flags.append("PK")
        if c.is_fk:
            flags.append("FK")
        if c.is_array:
            flags.append("array")
        flag_s = f"|{'|'.join(flags)}" if flags else ""
        vals_s = f" values={c.allowed_values[:8]}" if c.allowed_values else ""
        col_strs.append(f"{c.column_name}({c.data_type}{flag_s}{vals_s})")
    if col_strs:
        lines.append("  columns: " + ", ".join(col_strs))
    if t.display_columns:
        lines.append("  display_columns: " + ", ".join(t.display_columns))
    if include_rules and t.business_rules:
        lines.append("  BUSINESS RULES:")
        for br in t.business_rules[:4]:
            lines.append(f"    • {br}")
    return "\n".join(lines)


def build_schema_prompt(
    question: str,
    retrieval: RetrievalResult,
    token_budget: int | None = None,
    resolved_values: list[str] | None = None,
    unresolved_terms: list[str] | None = None,
    base_to_views: dict[str, list[str]] | None = None,
    clinic_or_scope_explicit: bool = False,
    record_scope: str | None = None,
) -> BuiltPrompt:
    budget = token_budget if token_budget is not None else settings.prompt_token_budget
    q_words = set(re.findall(r"[a-z0-9]+", question.lower()))

    sorted_tables = sorted(retrieval.tables, key=lambda r: r.score, reverse=True)
    # B5: Hide covered base tables from the prompt when a covering view is present & no scope is explicit
    if not clinic_or_scope_explicit and base_to_views:
        present = {rt.table.table_name for rt in sorted_tables}
        filtered_tables = [
            rt for rt in sorted_tables
            if not any(cv in present for cv in base_to_views.get(rt.table.table_name, []))
        ]
        if filtered_tables:
            sorted_tables = filtered_tables
    # Prepare per-table column lists sorted by relevance (never include sensitive columns)
    table_cols: dict[str, list[CatalogColumn]] = {}
    for rt in sorted_tables:
        non_sens = [c for c in rt.table.columns if not c.is_sensitive]
        non_sens.sort(key=lambda c: _col_relevance(c, q_words), reverse=True)
        table_cols[rt.table.table_name] = non_sens

    dropped: list[str] = []
    active_tables = list(sorted_tables)
    include_examples = True
    include_rules = True

    def _assemble(include_joins: bool = True) -> str:
        parts: list[str] = []
        if record_scope == "baseline":
            parts.append(
                "SCOPE REQUIREMENT: The user asked for BASELINE records. "
                "If querying a unified view with a `stage` column (e.g. v_diagnosis_all, v_comorbidity_all, v_chemo_radiation_all), "
                "filter with stage = 'baseline'. Otherwise query baseline tables only."
            )
        elif record_scope == "visit":
            parts.append(
                "SCOPE REQUIREMENT: The user asked for VISIT / FOLLOW-UP records. "
                "If querying a unified view with a `stage` column, filter with stage = 'visit'. "
                "Otherwise query visit tables/views (e.g. v_visit_all, v_latest_visit, *_visit_*) only, never baseline-only tables."
            )
        active_set = {rt.table.table_name for rt in active_tables}
        if include_joins and retrieval.join_instructions:
            kept_joins = [
                j for j in retrieval.join_instructions
                if sum(1 for t in active_set if f"`{t}`" in j) >= 2
            ]
            if kept_joins:
                parts.append("EXPLICIT JOIN CONDITIONS (Use these exact foreign key relationships):\n" + "\n".join(f"• {j}" for j in kept_joins))
        for rt in active_tables:
            parts.append(_format_table_block(rt, table_cols[rt.table.table_name], include_rules=include_rules))
        if include_examples and retrieval.examples:
            ex_lines = ["VERIFIED EXAMPLE QUERIES:"]
            for ex in retrieval.examples[:2]:
                ex_lines.append(f"  Q: {ex.question}\n  SQL: {ex.sql}")
            parts.append("\n".join(ex_lines))
        if resolved_values:
            parts.append("RESOLVED VALUES (use these exact database strings):\n" + "\n".join(f"• {rv}" for rv in resolved_values))
        if unresolved_terms:
            parts.append(
                "UNRESOLVED TERMS (these user words were not matched to catalog values — map them using SCHEMA CONTEXT if possible, "
                "or return status='needs_clarification' instead of guessing a value):\n"
                + "\n".join(f"• {ut}" for ut in unresolved_terms)
            )
        return "\n\n".join(parts)

    text = _assemble()
    tok_count = count_tokens(text)

    # Phase 1 pruning: drop non-PK/FK columns from lowest-score tables
    while tok_count > budget and active_tables:
        pruned_col = False
        for rt in reversed(active_tables):
            cols = table_cols[rt.table.table_name]
            removable = [i for i, c in enumerate(cols) if not c.is_pk and not c.is_fk and c.column_name != "is_active"]
            if len(cols) > 3 and removable:
                drop_idx = removable[-1]
                removed_c = cols.pop(drop_idx)
                dropped.append(f"{rt.table.table_name}.{removed_c.column_name}")
                pruned_col = True
                break
        if not pruned_col:
            break
        text = _assemble()
        tok_count = count_tokens(text)

    # Phase 2 pruning: drop examples, then rules, then lowest-score tables
    if tok_count > budget and include_examples:
        include_examples = False
        dropped.append("examples")
        text = _assemble()
        tok_count = count_tokens(text)

    if tok_count > budget and include_rules:
        include_rules = False
        dropped.append("business_rules")
        text = _assemble()
        tok_count = count_tokens(text)

    while tok_count > budget and len(active_tables) > 1:
        low_rt = active_tables.pop()
        dropped.append(low_rt.table.table_name)
        text = _assemble()
        tok_count = count_tokens(text)

    if tok_count > budget:
        text = _assemble(include_joins=False)
        tok_count = count_tokens(text)

    if dropped:
        logger.warning(
            "Schema prompt exceeded budget (%d tokens); pruned %d items: %s",
            budget,
            len(dropped),
            dropped[:10],
        )

    return BuiltPrompt(
        schema_text=text,
        token_count=tok_count,
        included_tables=[rt.table.table_name for rt in active_tables],
        dropped_for_budget=dropped,
    )
