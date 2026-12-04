"""
Token-budgeted schema prompt builder using tiktoken.
Never truncates silently: prunes low-relevance columns first, then low-score tables,
logs a warning, and returns dropped_for_budget metadata.
"""
from __future__ import annotations

import json
import logging
import re
from itertools import combinations

import tiktoken

from app.catalog.joins import JoinGraph
from app.catalog.models import BuiltPrompt, CatalogColumn, RetrievalResult, RetrievedTable, is_narrative_field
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
    include_values: bool = True,
) -> str:
    t = rt.table
    fq = t.table_name if t.schema_name == "public" else f"{t.schema_name}.{t.table_name}"
    active_tag = "[active-flag: is_active]" if t.is_active_col else ("[view: active records only — do NOT add is_active]" if t.kind == "view" else "[no is_active]")
    row_tag = " [catalog estimate: 0 rows]" if t.row_count == 0 else (f" [rows: {t.row_count}]" if t.row_count is not None else "")
    lines = [f"- {fq} {active_tag}{row_tag}: {t.description}"]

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
        if include_values and c.allowed_values and not is_narrative_field(c.column_name):
            shown = c.allowed_values if len(c.allowed_values) <= 30 else c.allowed_values[:8]
            vals_s = f" values={shown}"
        else:
            vals_s = ""
        col_strs.append(f"{c.column_name}({c.data_type}{flag_s}{vals_s})")
    if col_strs:
        lines.append("  columns: " + ", ".join(col_strs))
    if t.display_columns:
        lines.append("  display_columns: " + ", ".join(t.display_columns))
    col_names_lower = {c.column_name.lower() for c in cols if not c.is_sensitive}
    name_parts = [c.column_name for c in cols if not c.is_sensitive and c.role == "name_part"]
    if name_parts and "patient_name" not in col_names_lower:
        lines.append(
            f"  name_hint: no patient_name column; build as TRIM(CONCAT_WS(' ', {', '.join(name_parts)})) AS patient_name"
        )
    skip_fks = {"patient_id", "hospital_id", "created_by", "updated_by"}
    if "clinic_name" in col_names_lower:
        skip_fks.add("clinic_id")
    fk_cols = [c.column_name for c in cols if c.is_fk and c.column_name.lower() not in skip_fks]
    if fk_cols:
        lines.append("  fk_label_joins_required (LEFT JOIN target & select its label/clinic_name column): " + ", ".join(fk_cols))
    if include_rules and t.reviewed and t.business_rules:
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
    group_terms: list[tuple[str, list[tuple[str, str, str]]]] | None = None,
    required_fields: set[tuple[str, str]] | None = None,
    required_tables: set[str] | None = None,
    grounded_plan: dict | None = None,
) -> BuiltPrompt:
    budget = token_budget if token_budget is not None else settings.prompt_token_budget
    q_words = set(re.findall(r"[a-z0-9]+", question.lower()))
    group_columns = {
        (table, column)
        for _, candidates in group_terms or []
        for table, column, _ in candidates
    }

    join_columns: dict[str, set[str]] = {}
    join_endpoints: list[tuple[str, str]] = []
    graph = JoinGraph()
    for instruction in retrieval.join_instructions:
        columns = re.findall(r"`([^`]+)`\.(\w+)", instruction)
        if len(columns) == 2:
            join_endpoints.append((columns[0][0], columns[1][0]))
            graph.add_edge(*columns[0], *columns[1])
            for table, column in columns:
                join_columns.setdefault(table, set()).add(column)

    sorted_tables = sorted(retrieval.tables, key=lambda r: r.score, reverse=True)
    protected = group_columns | (required_fields or set())
    protected_tables = {table for table, _ in protected} | (required_tables or set())
    mandatory = protected_tables.copy()
    for source, target in combinations(sorted(mandatory), 2):
        for edge in graph.shortest_path(source, target) or ():
            protected_tables.update((edge.from_table, edge.to_table))
    rendered_relationships: list[str] = []
    # Prepare per-table column lists sorted by relevance (never include sensitive columns)
    table_cols: dict[str, list[CatalogColumn]] = {}
    for rt in sorted_tables:
        hits = {source.removeprefix("column:") for source in rt.evidence if source.startswith("column:")}
        non_sens = [c for c in rt.table.columns if not c.is_sensitive]
        non_sens.sort(
            key=lambda c: (
                (rt.table.table_name, c.column_name) in protected,
                c.column_name in hits,
                _col_relevance(c, q_words),
            ),
            reverse=True,
        )
        table_cols[rt.table.table_name] = non_sens

    dropped: list[str] = []
    active_tables = list(sorted_tables)
    include_examples = False
    include_rules = True

    def _assemble(include_joins: bool = True, include_values: bool = True) -> str:
        parts: list[str] = []
        rendered_relationships.clear()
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
        if settings.nl2sql_broad_terms == "contains":
            from app.llm.prompts import BROAD_TERM_RULE

            parts.append(BROAD_TERM_RULE)
        if settings.nl2sql_record_scope == "baseline":
            parts.append(
                "BASELINE DEPLOYMENT: every table in SCHEMA CONTEXT is a baseline source, whatever its name. "
                "A visit_id on its rows does not make them follow-up data; never filter on visit_id to select baseline rows."
            )
        active_set = {rt.table.table_name for rt in active_tables}
        if grounded_plan:
            parts.append("GROUNDED QUERY PLAN:\n" + json.dumps(grounded_plan, ensure_ascii=False))
        if group_terms:
            visible_columns = {
                (table, col.column_name)
                for table in active_set
                for col in table_cols[table]
            }
            group_context = [
                {
                    "concept": concept,
                    "scope": "all_members",
                    "related_catalog_values": [
                        {"field": f"{table}.{column}", "value": value}
                        for table, column, value in candidates
                        if (table, column) in visible_columns
                    ] if include_values else [],
                }
                for concept, candidates in group_terms
            ]
            header = (
                "GROUP FILTERS (the clinic rule applies; related labels show where the names are):"
                if settings.nl2sql_broad_terms == "contains"
                else "GROUP FILTERS (related labels are evidence, not a complete member list):"
            )
            parts.append(header + "\n" + json.dumps(group_context, ensure_ascii=False))
        if include_joins and retrieval.join_instructions:
            kept_joins = [
                j for j in retrieval.join_instructions
                if sum(1 for t in active_set if f"`{t}`" in j) >= 2
            ]
            if kept_joins:
                rendered_relationships.extend(kept_joins)
                parts.append(
                    "JOIN PLANNING: Choose the relationship that matches the question. "
                    "If multiple relationships imply different answers and the question does not specify which, "
                    "return status='needs_clarification'. Preserve the metric's row grain when aggregating."
                )
                parts.append("EXPLICIT JOIN CONDITIONS (Use these valid foreign key relationships):\n" + "\n".join(f"• {j}" for j in kept_joins))
        if include_rules:
            parts.append("DATA AVAILABILITY RULE: A catalog row estimate of zero may be stale or may represent a valid empty result. Use the source matching the requested clinical scope and execute the query.")
        for rt in active_tables:
            parts.append(_format_table_block(rt, table_cols[rt.table.table_name], include_rules=include_rules or rt.table.table_name in mandatory, include_values=include_values))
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

    # Phase 1 pruning: drop non-PK/FK/non-display columns from lowest-score tables first
    while tok_count > budget and active_tables:
        pruned_col = False
        for rt in reversed(active_tables):
            cols = table_cols[rt.table.table_name]
            disp_set = {dc.lower() for dc in rt.table.display_columns}
            required = join_columns.get(rt.table.table_name, set())
            removable = [
                i for i, c in enumerate(cols)
                if (rt.table.table_name, c.column_name) not in protected and not c.is_pk and not c.is_fk and c.column_name not in required and c.column_name != "is_active" and c.column_name.lower() not in disp_set
            ]
            if not removable:
                removable = [i for i, c in enumerate(cols) if (rt.table.table_name, c.column_name) not in protected and not c.is_pk and not c.is_fk and c.column_name not in required and c.column_name != "is_active"]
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
        active_names = {rt.table.table_name for rt in active_tables}
        neighbors = {name: set() for name in active_names}
        for left, right in join_endpoints:
            if left in active_names and right in active_names:
                neighbors[left].add(right)
                neighbors[right].add(left)
        # Remove weak endpoints before a bridge used by the remaining tables.
        removable_tables = [i for i, rt in enumerate(active_tables) if rt.table.table_name not in protected_tables]
        if not removable_tables:
            break
        index = min(
            removable_tables,
            key=lambda i: (
                len(neighbors[active_tables[i].table.table_name]) > 1,
                -i,
            ),
        )
        low_rt = active_tables.pop(index)
        dropped.append(low_rt.table.table_name)
        text = _assemble()
        tok_count = count_tokens(text)

    if tok_count > budget and not protected_tables:
        text = _assemble(include_joins=False)
        tok_count = count_tokens(text)

    # Hard ceiling fallback: drop allowed_values / remaining non-PK columns if 1 table still exceeds tight budget
    if tok_count > budget and active_tables:
        for rt in active_tables:
            columns = table_cols.get(rt.table.table_name, [])
            required = join_columns.get(rt.table.table_name, set())
            pinned = [
                column for column in columns
                if column.is_pk or column.column_name in required
                or (rt.table.table_name, column.column_name) in protected
            ]
            table_cols[rt.table.table_name] = pinned or columns[:2]
        text = _assemble(include_joins=bool(protected_tables), include_values=False)
        tok_count = count_tokens(text)
    if tok_count > budget and _ENC is not None and not protected_tables:
        ids = _ENC.encode(text)[:budget]
        text = _ENC.decode(ids)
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
        included_columns={rt.table.table_name: [c.column_name for c in table_cols[rt.table.table_name]] for rt in active_tables},
        included_relationships=rendered_relationships.copy(),
        reviewed_rule_tables=[rt.table.table_name for rt in active_tables
                              if rt.table.reviewed and rt.table.business_rules
                              and (include_rules or rt.table.table_name in mandatory)],
        dropped_for_budget=dropped,
    )
