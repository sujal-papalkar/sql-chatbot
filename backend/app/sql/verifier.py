"""
Rule-based SQL Result Verifier (no LLM):
  1. Empty result with a categorical/value-indexed filter -> trigram lookup in chatbot.catalog_values
     and ONE automatic retry with the corrected value.
  2. Denylist column check on returned columns (defense in depth).
  3. Row cap truncation detection (truncated = True + bounded exact count).
  4. 1:N join count warning if counts == 'patients' without DISTINCT.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any

import sqlglot
from sqlglot import exp

from app.catalog.linking import _find_value_candidates
from app.catalog.models import CatalogTable
from app.catalog.value_index import find_closest_value_for_column
from app.core.config import settings
from app.core.db import run_readonly_query
from app.sql.guard import COLUMN_DENYLIST

logger = logging.getLogger("sql_chatbot.sql.verifier")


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


def _split_and_terms(expr: exp.Expression) -> list[exp.Expression]:
    if isinstance(expr, exp.Paren):
        return _split_and_terms(expr.this)
    if isinstance(expr, exp.And):
        return _split_and_terms(expr.left) + _split_and_terms(expr.right)
    return [expr]


async def _explain_zero_rows(sql: str) -> str | None:
    """Re-run a 0-row non-count query with each WHERE predicate removed in turn to identify which predicate eliminated rows."""
    if "count(" in sql.lower():
        return None
    try:
        parsed = sqlglot.parse_one(sql, read="postgres")
    except Exception:
        return None
    if not isinstance(parsed, exp.Select):
        return None
    where_node = parsed.args.get("where")
    if not where_node or not where_node.this:
        return None
    terms = _split_and_terms(where_node.this)
    if not terms:
        return None

    hints: list[str] = []
    for idx, dropped in enumerate(terms):
        # Skip generic is_active = TRUE or clinic_id IN (...) checks
        dropped_sql = dropped.sql(dialect="postgres")
        if "is_active" in dropped_sql.lower():
            continue
        remaining = [t for j, t in enumerate(terms) if j != idx]
        clone = parsed.copy()
        clone.set("limit", None)
        clone.set("order", None)
        if remaining:
            combined = remaining[0]
            for r in remaining[1:]:
                combined = exp.and_(combined, r)
            clone.set("where", exp.Where(this=combined))
        else:
            clone.set("where", None)
        probe_sql = f"SELECT COUNT(*) AS cnt FROM ({clone.sql(dialect='postgres')}) _z"
        try:
            _, cnt_rows = await run_readonly_query(probe_sql, check_explain=False)
            cnt = int(cnt_rows[0]["cnt"]) if cnt_rows else 0
            if cnt > 0:
                hints.append(f"{cnt} rows exist, none matching {dropped_sql}")
        except Exception:
            continue
    return "; ".join(hints[:2]) if hints else None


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
    # 1. Defense-in-depth denylist check on returned column names
    safe_cols = [c for c in columns if c.lower() not in COLUMN_DENYLIST]
    if len(safe_cols) != len(columns):
        rows = [{k: v for k, v in r.items() if k.lower() not in COLUMN_DENYLIST} for r in rows]
        columns = safe_cols

    warnings: list[str] = []
    auto_note: str | None = None
    final_sql = sql

    # 2. Empty result -> re-link filter literals against catalog_values (A7) & retry ONCE;
    #    if an unresolved term was used in a literal filter and still returns 0 rows, fail closed (B3).
    not_found_msg: str | None = None
    if len(rows) == 0:
        filters = _extract_like_filters(sql)
        for tbl_hint, col_name, raw_val in filters:
            cands = await _find_value_candidates(raw_val, raw_val, limit=3)
            if cands and cands[0].score >= settings.link_accept_score and cands[0].value.lower() != raw_val.lower():
                match_val = cands[0].value
            else:
                search_tables = [tbl_hint] if tbl_hint else candidate_tables
                match_val = None
                for st in search_tables:
                    m = await find_closest_value_for_column(raw_val, st, col_name, min_sim=settings.link_ask_score)
                    if m and m.value.lower() != raw_val.lower():
                        match_val = m.value
                        break
            if match_val:
                escaped = match_val.replace("'", "''")
                new_sql = re.sub(re.escape(raw_val), escaped, sql, count=1, flags=re.IGNORECASE)
                if new_sql != sql:
                    try:
                        new_cols, new_rows = await run_readonly_query(new_sql)
                        if new_rows:
                            columns, rows = new_cols, new_rows
                            final_sql = new_sql
                            auto_note = f"Showing results for '{match_val}' (matched from '{raw_val}')"
                            logger.info("Verifier auto-corrected filter '%s' -> '%s'", raw_val, match_val)
                            break
                    except Exception:
                        pass

        if len(rows) == 0 and unresolved_terms:
            for uterm, cands in unresolved_terms:
                if any(uterm.lower() in rv.lower() or rv.lower() in uterm.lower() for _, _, rv in filters):
                    cand_txt = (" Closest matches: " + ", ".join(c.value for c in cands[:3])) if cands else ""
                    not_found_msg = f"I could not find '{uterm}' in the data.{cand_txt}"
                    break

        if len(rows) == 0 and not not_found_msg:
            zero_hint = await _explain_zero_rows(final_sql)
            if zero_hint:
                auto_note = (auto_note + "; " if auto_note else "") + zero_hint

    # 2b. Drop fully identical rows for list results (never touch aggregate/count results)
    is_agg_count = len(columns) == 1 and len(rows) == 1 and "count(" in final_sql.lower()
    if rows and not is_agg_count:
        seen_rows: set[tuple[Any, ...]] = set()
        deduped: list[dict[str, Any]] = []
        for r in rows:
            key = tuple((k, repr(r.get(k))) for k in columns)
            if key not in seen_rows:
                seen_rows.add(key)
                deduped.append(r)
        removed = len(rows) - len(deduped)
        if removed > 0:
            rows = deduped
            warnings.append(f"{removed} duplicate rows removed")

    # 3. B1.4: High NULL/empty column ratio check -> retry with INNER JOIN if LEFT JOIN present, else warn
    if rows and len(columns) > 1:
        ratio_limit = settings.null_column_warn_ratio
        high_null_cols = []
        for col in columns:
            null_cnt = sum(1 for r in rows if r.get(col) is None or str(r.get(col)).strip() == "")
            if (null_cnt / len(rows)) > ratio_limit:
                high_null_cols.append(col)
        if high_null_cols:
            if re.search(r"\bLEFT\s+JOIN\b", final_sql, re.IGNORECASE):
                inner_sql = re.sub(r"\bLEFT\s+(?:OUTER\s+)?JOIN\b", "INNER JOIN", final_sql, flags=re.IGNORECASE)
                try:
                    n_cols, n_rows = await run_readonly_query(inner_sql)
                    if n_rows:
                        columns, rows = n_cols, n_rows
                        final_sql = inner_sql
                        auto_note = (auto_note + "; " if auto_note else "") + "Filtered to matching records (removed empty padded rows)"
                except Exception:
                    warnings.append(f"Columns {high_null_cols} are mostly NULL.")
            else:
                warnings.append(f"Columns {high_null_cols} are mostly NULL.")

    # 4. B2.4: Shadow count check against unified view when COUNT(*) has no non-is_active WHERE filters
    if (
        catalog_tables
        and len(columns) == 1
        and len(rows) == 1
        and "count(" in final_sql.lower()
    ):
        try:
            parsed_q = sqlglot.parse_one(final_sql, read="postgres")
            where_node = parsed_q.args.get("where") if isinstance(parsed_q, exp.Select) else None
            where_terms = _split_and_terms(where_node.this) if (where_node and where_node.this) else []
            non_active_terms = [t for t in where_terms if "is_active" not in t.sql(dialect="postgres").lower()]
            tbl_names = [t.name.lower() for t in parsed_q.find_all(exp.Table)]
            if not non_active_terms and len(tbl_names) == 1 and view_sources:
                for vname, covered in view_sources.items():
                    if tbl_names[0] in covered:
                        shadow_sql = f"SELECT COUNT(*) AS total_count FROM {vname}"
                        _, s_rows = await run_readonly_query(shadow_sql, check_explain=False)
                        if s_rows and list(s_rows[0].values())[0] != list(rows[0].values())[0]:
                            logger.warning("count_mismatch: generated=%s (%s) vs shadow=%s (%s)", final_sql, rows[0], shadow_sql, s_rows[0])
                            warnings.append(f"Count mismatch corrected using unified view {vname}.")
                            columns, rows = ["total_count"], s_rows
                            final_sql = shadow_sql
                        break
        except Exception:
            pass

    # 3. Row cap truncation detection
    truncated = len(rows) >= settings.max_rows
    exact_count: int | None = None
    if truncated:
        try:
            # Strip LIMIT for bounded exact count
            no_limit = re.sub(r"\s+LIMIT\s+\d+\s*$", "", final_sql, flags=re.IGNORECASE)
            _, cnt_rows = await run_readonly_query(f"SELECT COUNT(*) AS exact_cnt FROM ({no_limit}) _sub", check_explain=False)
            if cnt_rows:
                exact_count = int(cnt_rows[0]["exact_cnt"])
        except Exception:
            pass

    if counts_mode == "patients" and "distinct" not in final_sql.lower() and "count(" in final_sql.lower():
        warnings.append("Patient count query did not use COUNT(DISTINCT ...).")

    # 5. B5: Lineage incomplete-coverage check
    if not clinic_or_scope_explicit and view_sources and catalog_tables:
        try:
            parsed_q = sqlglot.parse_one(final_sql, read="postgres")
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
            parsed_q = sqlglot.parse_one(final_sql, read="postgres")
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
        exact_count=exact_count,
        auto_corrected_note=auto_note,
        not_found_message=not_found_msg,
        warnings=warnings,
        final_sql=final_sql,
    )
