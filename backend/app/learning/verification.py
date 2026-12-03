"""Independent SQL verification against an independently authored reference query."""
from __future__ import annotations

from collections import Counter
import json
from collections.abc import Awaitable, Callable
from typing import Any

import sqlglot
from sqlglot import exp

from app.core.config import settings


def result_multiset(rows: list[dict[str, Any]]) -> Counter:
    return Counter(
        tuple(sorted(
            (field, type(value).__name__, json.dumps(value, sort_keys=True, default=str))
            for field, value in row.items()
        ))
        for row in rows
    )


def is_constant_free_and_safe(
    parsed: exp.Expression,
    reference_tree: exp.Expression,
    catalog_tables: dict[str, Any],
) -> bool:
    """Return True only when both candidate and reference SQL are structural and free of literal values."""
    allowed_identifiers = {
        identifier.lower()
        for name, table in catalog_tables.items()
        for identifier in (name, table.schema_name, *(column.column_name for column in table.columns))
    } | {"count", "total", "total_count", "public"}
    return all(
        not tree.find(exp.Parameter, exp.Placeholder)
        and all(
            isinstance(literal.parent, (exp.Limit, exp.Offset)) and literal.is_int
            for literal in tree.find_all(exp.Literal)
        )
        and all(identifier.name.lower() in allowed_identifiers for identifier in tree.find_all(exp.Identifier))
        for tree in (parsed, reference_tree)
    )


async def verify_candidate_against_reference(
    *,
    candidate_sql: str,
    reference_sql: str,
    guard_fn: Callable[..., str],
    guard_context: dict[str, Any],
    execute_fn: Callable[[str], Awaitable[tuple[list[str], list[dict[str, Any]]]]],
) -> tuple[str, str, list[str]]:
    """Validate and execute both candidate and reference SQL, raising ValueError on mismatch."""
    if candidate_sql.strip().rstrip(";") == reference_sql.strip().rstrip(";"):
        raise ValueError("The reference must be independently authored.")
    safe_sql = guard_fn(candidate_sql, **guard_context)
    safe_ref = guard_fn(reference_sql, **guard_context)
    columns, rows = await execute_fn(safe_sql)
    ref_columns, expected = await execute_fn(safe_ref)
    if (
        columns != ref_columns
        or not rows
        or len(rows) >= settings.max_rows
        or len(expected) >= settings.max_rows
        or result_multiset(rows) != result_multiset(expected)
    ):
        raise ValueError("Feedback SQL did not match a nonempty, uncapped reference result.")

    parsed = sqlglot.parse_one(safe_sql, read="postgres")
    cte_names = {cte.alias_or_name.lower() for cte in parsed.find_all(exp.CTE) if cte.alias_or_name}
    tables = sorted({
        tbl.name.lower()
        for tbl in parsed.find_all(exp.Table)
        if tbl.name.lower() not in cte_names and tbl.name.lower() in guard_context.get("catalog_tables", {})
    })
    return safe_sql, safe_ref, tables
