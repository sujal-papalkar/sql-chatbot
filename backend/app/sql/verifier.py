"""Inspect query results without changing the executed statement or its rows."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import sqlglot
from sqlglot import exp

from app.catalog.models import CatalogTable
from app.core.config import settings
from app.sql.guard import COLUMN_DENYLIST


@dataclass
class VerificationResult:
    columns: list[str]
    rows: list[dict[str, Any]]
    truncated: bool = False
    exact_count: int | None = None
    auto_corrected_note: str | None = None
    not_found_message: str | None = None
    warnings: list[str] = field(default_factory=list)
    final_sql: str = ""


def _extract_like_filters(sql: str) -> list[tuple[str | None, str, str]]:
    """Returns [(table_alias, column_name, raw_literal)] for ILIKE/=/LIKE filters."""
    out: list[tuple[str | None, str, str]] = []
    try:
        parsed = sqlglot.parse_one(sql, read="postgres")
    except Exception:
        return out

    alias_map: dict[str, str] = {}
    for t in parsed.find_all(exp.Table):
        alias_map[(t.alias or t.name).lower()] = t.name.lower()

    for node in parsed.find_all(exp.ILike, exp.Like, exp.EQ):
        left = node.this
        right = node.expression
        if isinstance(left, exp.Column) and isinstance(right, exp.Literal) and right.is_string:
            tbl = alias_map.get((left.table or "").lower()) if left.table else None
            val = right.this.strip("%").strip()
            if val and len(val) >= 3:
                out.append((tbl, left.name.lower(), val))
    return out


def verify_result(
    *,
    sql: str,
    columns: list[str],
    rows: list[dict[str, Any]],
    counts_mode: str = "records",
    catalog_tables: dict[str, CatalogTable] | None = None,
    unresolved_terms: list[tuple[str, list[Any]]] | None = None,
    view_sources: dict[str, set[str]] | None = None,
    clinic_or_scope_explicit: bool = False,
    record_scope: str | None = None,
) -> VerificationResult:
    # 1. Defense-in-depth denylist check on returned column names
    safe_cols = [c for c in columns if c.lower() not in COLUMN_DENYLIST]
    if len(safe_cols) != len(columns):
        rows = [{k: v for k, v in r.items() if k.lower() not in COLUMN_DENYLIST} for r in rows]
        columns = safe_cols

    warnings: list[str] = []
    not_found_msg: str | None = None
    is_zero_count = (
        len(rows) == 1
        and len(columns) == 1
        and "count(" in sql.lower()
        and rows[0].get(columns[0]) == 0
    )
    if (not rows or is_zero_count) and unresolved_terms:
        filters = _extract_like_filters(sql)
        for term, candidates in unresolved_terms:
            if any(term.lower() == value.lower() for _, _, value in filters):
                choices = ", ".join(candidate.value for candidate in candidates[:3])
                not_found_msg = f"I could not resolve '{term}' in the data."
                if choices:
                    not_found_msg += f" Closest matches: {choices}"
                break

    if rows and len(columns) > 1:
        ratio_limit = settings.null_column_warn_ratio
        high_null_cols = []
        for col in columns:
            null_cnt = sum(1 for r in rows if r.get(col) is None or str(r.get(col)).strip() == "")
            if (null_cnt / len(rows)) > ratio_limit:
                high_null_cols.append(col)
        if high_null_cols:
            warnings.append(f"Columns {high_null_cols} are mostly NULL.")

    truncated = len(rows) >= settings.max_rows

    if counts_mode == "patients" and "distinct" not in sql.lower() and "count(" in sql.lower():
        warnings.append("Patient count query did not use COUNT(DISTINCT ...).")

    # 5. B5: Lineage incomplete-coverage check
    if not clinic_or_scope_explicit and view_sources and catalog_tables:
        try:
            parsed_q = sqlglot.parse_one(sql, read="postgres")
            fact_tbls = {
                t.name.lower()
                for t in parsed_q.find_all(exp.Table)
                if t.name.lower() in catalog_tables and catalog_tables[t.name.lower()].kind == "table"
            }
            if fact_tbls:
                for vname, covered in view_sources.items():
                    if fact_tbls < covered:
                        warnings.append(f"incomplete_coverage: {sorted(fact_tbls)} is a subset of {vname}")
                        break
        except Exception:
            pass

    # 6. Semantic baseline vs visit scope verification
    if record_scope in ("baseline", "visit"):
        try:
            parsed_q = sqlglot.parse_one(sql, read="postgres")
            used_tbls = [t.name.lower() for t in parsed_q.find_all(exp.Table)]
            if record_scope == "baseline":
                bad = [t for t in used_tbls if "_visit" in t or t in ("v_visit_all", "v_latest_visit")]
                if bad:
                    warnings.append(f"scope_mismatch: baseline query referenced visit table(s): {bad}")
            elif record_scope == "visit":
                bad = [t for t in used_tbls if "_baseline" in t]
                if bad:
                    warnings.append(f"scope_mismatch: visit query referenced baseline table(s): {bad}")
        except Exception:
            pass

    return VerificationResult(
        columns=columns,
        rows=rows,
        truncated=truncated,
        not_found_message=not_found_msg,
        warnings=warnings,
        final_sql=sql,
    )


async def verify_and_maybe_retry(
    *,
    sql: str,
    columns: list[str],
    rows: list[dict[str, Any]],
    candidate_tables: list[str],
    counts_mode: str = "records",
    catalog_tables: dict[str, CatalogTable] | None = None,
    unresolved_terms: list[tuple[str, list[Any]]] | None = None,
    view_sources: dict[str, set[str]] | None = None,
    clinic_or_scope_explicit: bool = False,
    record_scope: str | None = None,
) -> VerificationResult:
    """Compatibility entry point for callers of the former asynchronous verifier."""
    return verify_result(
        sql=sql, columns=columns, rows=rows, counts_mode=counts_mode,
        catalog_tables=catalog_tables, unresolved_terms=unresolved_terms,
        view_sources=view_sources, clinic_or_scope_explicit=clinic_or_scope_explicit,
        record_scope=record_scope,
    )
