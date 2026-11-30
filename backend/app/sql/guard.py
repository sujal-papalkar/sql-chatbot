"""
Catalog-Driven SQL Security Boundary & Semantic Guard for PostgreSQL.
- Strictly enforces read-only SELECT (blocks DDL/DML, nested write expressions, comments, multiple statements).
- Blocks system catalogs and `chatbot` schema access.
- Enforces role-based table access and optional clinic_id scoping (CurrentUser.allowed_clinic_ids).
- Validates table & column existence against catalog metadata.
- Rewrites COUNT(*) -> COUNT(DISTINCT parent.id) on 1:N joins when counts == 'patients', logging every rewrite.
- Enforces max_rows limit.
"""
from __future__ import annotations

import logging
import re
from typing import Any

import sqlglot
from sqlglot import exp

from app.catalog.models import CatalogFK, CatalogTable
from app.core.config import settings

logger = logging.getLogger("sql_chatbot.sql.guard")

BANNED_KEYWORDS = (
    "INTO OUTFILE", "INTO DUMPFILE", "LOAD_FILE", "LOAD DATA",
    "INFORMATION_SCHEMA", "PG_CATALOG.", "SYS.", "PG_READ_FILE",
    "PG_SLEEP(", "BENCHMARK(", "SLEEP(", "COPY ", "CHATBOT.",
)

DEFAULT_SECURITY_TABLES = {
    "user_master", "role_master", "permission_master", "role_permission_mapping",
    "user_role_mapping", "alembic_version", "audit_job", "transaction_audit",
}

COLUMN_DENYLIST = {
    "id_number", "photo", "password", "password_hash",
    "salt", "secret", "token", "refresh_token", "api_key",
}

ALLOWED_SPECIAL_IDENTIFIERS = {
    "year", "month", "day", "hour", "minute", "second",
    "quarter", "dow", "doy", "epoch", "current_date", "now",
}


class SQLGuardError(Exception):
    pass


def check_role_table_access(
    role: str,
    tables_used: set[str],
    security_tables: set[str] | None = None,
) -> None:
    norm_role = (role or "").lower().replace("_", "")
    sec = security_tables or DEFAULT_SECURITY_TABLES
    if norm_role == "doctor":
        blocked = tables_used & sec
        if blocked:
            raise SQLGuardError(
                f"Access denied: Doctors cannot query security/system tables: {', '.join(sorted(blocked))}"
            )
    elif norm_role == "clinicadmin":
        cred_tables = sec & {"user_master", "role_master", "permission_master", "role_permission_mapping", "user_role_mapping"}
        blocked = tables_used & cred_tables
        if blocked:
            raise SQLGuardError(
                f"Access denied: Clinic Admins cannot query credential/role tables: {', '.join(sorted(blocked))}"
            )


def _clinic_ref_columns(
    catalog_tables: dict[str, CatalogTable],
    catalog_fks: list[CatalogFK] | None = None,
) -> dict[str, str]:
    """
    Determine which catalog tables carry a clinic reference column, using
    catalog column roles (`clinic_ref`) and FKs to the clinic table.
    """
    clinic_cols: dict[str, str] = {}
    clinic_target_tables: set[str] = set()

    for tname, ct in catalog_tables.items():
        for col in ct.columns:
            if col.role == "clinic_ref":
                clinic_cols[tname.lower()] = col.column_name
                if catalog_fks:
                    for fk in catalog_fks:
                        if (
                            fk.src_table.split(".")[-1].lower() == tname.lower()
                            and fk.src_column.lower() == col.column_name.lower()
                        ):
                            clinic_target_tables.add(fk.dst_table.split(".")[-1].lower())

    if catalog_fks and clinic_target_tables:
        for fk in catalog_fks:
            dst = fk.dst_table.split(".")[-1].lower()
            src = fk.src_table.split(".")[-1].lower()
            if dst in clinic_target_tables and src in catalog_tables and src not in clinic_cols:
                clinic_cols[src] = fk.src_column

    return clinic_cols


def _direct_select_tables(sel: exp.Select) -> list[tuple[exp.Table, exp.Join | None]]:
    """Return direct (Table, Join|None) references in `sel`'s own FROM/JOIN clauses."""
    tbl_nodes: list[tuple[exp.Table, exp.Join | None]] = []
    from_clause = sel.args.get("from_")
    if from_clause:
        if isinstance(from_clause.this, exp.Table):
            tbl_nodes.append((from_clause.this, None))
        for expr in from_clause.args.get("expressions") or []:
            if isinstance(expr, exp.Table):
                tbl_nodes.append((expr, None))
    for j in sel.args.get("joins") or []:
        if isinstance(j.this, exp.Table):
            tbl_nodes.append((j.this, j))
    return tbl_nodes


def _and_clause(existing: exp.Expression | None, cond: exp.Expression) -> exp.Expression:
    if existing is None:
        return cond
    lhs = exp.Paren(this=existing) if isinstance(existing, exp.Or) else existing
    return exp.and_(lhs, cond)


def _top_level_and_terms(expr: exp.Expression | None) -> list[exp.Expression]:
    """Flatten top-level AND conjunctions without descending into OR branches."""
    if expr is None:
        return []
    if isinstance(expr, exp.Paren):
        return _top_level_and_terms(expr.this)
    if isinstance(expr, exp.And):
        return _top_level_and_terms(expr.left) + _top_level_and_terms(expr.right)
    return [expr]


def _matches_clinic_in(term: exp.Expression, alias_l: str, col_l: str, allowed_set: set[int]) -> bool:
    if not isinstance(term, exp.In) or not isinstance(term.this, exp.Column):
        return False
    if (term.this.table or "").lower() != alias_l or term.this.name.lower() != col_l:
        return False
    vals: set[int] = set()
    for item in term.expressions or []:
        if not isinstance(item, exp.Literal) or not item.is_int:
            return False
        vals.add(int(item.this))
    return bool(vals) and vals.issubset(allowed_set)


def _enforce_clinic_scope(
    parsed: exp.Expression,
    allowed_clinic_ids: list[int],
    catalog_tables: dict[str, CatalogTable],
    clinic_ref_cols: dict[str, str],
) -> None:
    """Inject clinic scope predicate into EVERY exp.Select in the AST (top-level, UNION, CTE, subqueries)."""
    if not allowed_clinic_ids or not clinic_ref_cols:
        return
    cte_names = {cte.alias_or_name.lower() for cte in parsed.find_all(exp.CTE) if cte.alias_or_name}
    ids_expr = [exp.Literal.number(cid) for cid in allowed_clinic_ids]

    for sel in parsed.find_all(exp.Select):
        for tbl_node, join_node in _direct_select_tables(sel):
            tname = tbl_node.name.lower()
            if tname in cte_names:
                continue
            clinic_col = clinic_ref_cols.get(tname)
            if not clinic_col:
                continue
            alias = tbl_node.alias or tbl_node.name
            cond = exp.In(
                this=exp.column(clinic_col, table=alias),
                expressions=list(ids_expr),
            )
            if join_node and (join_node.side or "").upper() == "LEFT" and join_node.args.get("on"):
                join_node.set("on", _and_clause(join_node.args["on"], cond))
            else:
                existing_where = sel.args.get("where")
                sel.set("where", exp.Where(this=_and_clause(existing_where.this if existing_where else None, cond)))


def _verify_clinic_scope(
    parsed: exp.Expression,
    allowed_clinic_ids: list[int],
    clinic_ref_cols: dict[str, str],
    view_sources: dict[str, set[str]] | None = None,
) -> None:
    """
    Fail-closed verification pass: prove every scoped table reference across all
    SELECTs sits under a matching top-level AND clinic scope predicate.
    Rejects queries referencing views over scoped tables that do not expose a clinic_ref column.
    """
    if not allowed_clinic_ids:
        return
    allowed_set = set(allowed_clinic_ids)
    cte_names = {cte.alias_or_name.lower() for cte in parsed.find_all(exp.CTE) if cte.alias_or_name}

    for sel in parsed.find_all(exp.Select):
        where_node = sel.args.get("where")
        where_terms = _top_level_and_terms(where_node.this if where_node else None)
        for tbl_node, join_node in _direct_select_tables(sel):
            tname = tbl_node.name.lower()
            if tname in cte_names:
                continue

            if view_sources and tname in view_sources and tname not in clinic_ref_cols:
                if any(src.split(".")[-1].lower() in clinic_ref_cols for src in view_sources[tname]):
                    raise SQLGuardError(
                        f"Access denied: view '{tname}' references a clinic-scoped table without exposing a clinic scope column."
                    )

            clinic_col = clinic_ref_cols.get(tname)
            if not clinic_col:
                continue

            alias_l = (tbl_node.alias or tbl_node.name).lower()
            col_l = clinic_col.lower()
            scoped_in_where = any(_matches_clinic_in(t, alias_l, col_l, allowed_set) for t in where_terms)
            scoped_in_left_on = False
            if join_node and (join_node.side or "").upper() == "LEFT" and join_node.args.get("on"):
                on_terms = _top_level_and_terms(join_node.args["on"])
                scoped_in_left_on = any(_matches_clinic_in(t, alias_l, col_l, allowed_set) for t in on_terms)

            if not (scoped_in_where or scoped_in_left_on):
                raise SQLGuardError(
                    f"Clinic scope verification failed for table '{tname}' (alias '{alias_l}')."
                )


def _enforce_is_active(parsed: exp.Expression, catalog_tables: dict[str, CatalogTable], rewrites_out: list[str]) -> None:
    """Enforces is_active = TRUE on active-flagged tables across SELECTs, UNIONs, CTEs, and subqueries."""
    for sel in parsed.find_all(exp.Select):
        where_sql = sel.args["where"].sql(dialect="postgres").lower() if sel.args.get("where") else ""
        from_clause = sel.args.get("from_")
        tbl_nodes: list[tuple[exp.Table, exp.Join | None]] = []
        if from_clause and isinstance(from_clause.this, exp.Table):
            tbl_nodes.append((from_clause.this, None))
        for j in sel.args.get("joins") or []:
            if isinstance(j.this, exp.Table):
                tbl_nodes.append((j.this, j))

        for tbl_node, join_node in tbl_nodes:
            tname = tbl_node.name.lower()
            ct = catalog_tables.get(tname)
            if not ct or not ct.is_active_col:
                continue
            alias = (tbl_node.alias or tbl_node.name)
            al_l = alias.lower()
            on_sql = join_node.args["on"].sql(dialect="postgres").lower() if (join_node and join_node.args.get("on")) else ""
            if f"{al_l}.is_active" in where_sql or f"{al_l}.is_active" in on_sql or (len(tbl_nodes) == 1 and "is_active" in where_sql):
                continue
            cond = exp.EQ(this=exp.column("is_active", table=alias), expression=exp.Boolean(this=True))
            if join_node and (join_node.side or "").upper() == "LEFT" and join_node.args.get("on"):
                join_node.set("on", exp.and_(join_node.args["on"], cond))
            else:
                existing_where = sel.args.get("where")
                if existing_where:
                    sel.set("where", exp.Where(this=exp.and_(existing_where.this, cond)))
                else:
                    sel.set("where", exp.Where(this=cond))
                where_sql = sel.args["where"].sql(dialect="postgres").lower()
            rewrites_out.append(f"Injected {alias}.is_active = TRUE")


def _rewrite_left_joins(parsed: exp.Expression, rewrites_out: list[str]) -> None:
    """Rewrites LEFT JOIN -> INNER JOIN when right-side columns are selected and no IS NULL check exists."""
    for sel in parsed.find_all(exp.Select):
        where_node = sel.args.get("where")
        is_null_aliases: set[str] = set()
        if where_node:
            for n in where_node.find_all(exp.Is):
                if isinstance(n.this, exp.Column) and n.this.table:
                    is_null_aliases.add(n.this.table.lower())
        selected_aliases = {c.table.lower() for e_item in sel.expressions for c in e_item.find_all(exp.Column) if c.table}
        for j in sel.args.get("joins") or []:
            if (j.side or "").upper() == "LEFT" and isinstance(j.this, exp.Table):
                al = (j.this.alias or j.this.name).lower()
                if al in selected_aliases and al not in is_null_aliases:
                    j.set("side", None)
                    rewrites_out.append(f"Rewrote LEFT JOIN on {j.this.name} to INNER JOIN")


def validate_and_rewrite_sql(
    sql: str,
    *,
    role: str,
    catalog_tables: dict[str, CatalogTable],
    one_to_many_tables: set[str],
    security_tables: set[str] | None = None,
    counts_mode: str = "records",
    allowed_clinic_ids: list[int] | None = None,
    patient_root: str = "",
    include_inactive: bool = False,
    include_missing: bool = False,
    clinic_or_scope_explicit: bool = True,
    base_to_views: dict[str, list[str]] | None = None,
    view_sources: dict[str, set[str]] | None = None,
    catalog_fks: list[CatalogFK] | None = None,
    record_scope: str | None = None,
    rewrites_out: list[str] | None = None,
) -> str:
    raw = (sql or "").strip()
    if not raw:
        raise SQLGuardError("Empty SQL query.")

    if "--" in raw or "/*" in raw:
        raise SQLGuardError("SQL comments are not allowed.")

    upper = raw.upper()
    for kw in BANNED_KEYWORDS:
        if kw in upper:
            raise SQLGuardError(f"Blocked keyword/schema in SQL: {kw}")

    try:
        statements = sqlglot.parse(raw, read="postgres")
    except Exception as exc:
        raise SQLGuardError(f"SQL syntax error: {exc}") from exc

    if len(statements) != 1 or statements[0] is None:
        raise SQLGuardError("Exactly one SQL statement is allowed.")

    parsed = statements[0]
    if not isinstance(parsed, (exp.Select, exp.Union)):
        raise SQLGuardError("Only SELECT (or WITH ... SELECT / UNION) statements are allowed.")

    for forbidden in (exp.Insert, exp.Update, exp.Delete, exp.Drop, exp.Create, exp.Alter, exp.Command):
        if list(parsed.find_all(forbidden)):
            raise SQLGuardError(f"Forbidden SQL operation: {forbidden.__name__}")

    # Block SELECT *
    for star in parsed.find_all(exp.Star):
        if not isinstance(star.parent, exp.Count):
            raise SQLGuardError("SELECT * is not allowed; specify explicit columns.")

    # Block CROSS JOIN
    for j in parsed.find_all(exp.Join):
        if (j.kind or "").upper() == "CROSS":
            raise SQLGuardError("CROSS JOIN is not allowed.")
        if not j.args.get("on") and not j.args.get("using") and (j.side or "").upper() != "NATURAL":
            raise SQLGuardError("JOIN without ON condition is not allowed.")

    # Collect referenced tables & aliases (excluding CTE names)
    cte_names = {cte.alias_or_name.lower() for cte in parsed.find_all(exp.CTE) if cte.alias_or_name}
    tables_used: set[str] = set()
    alias_to_table: dict[str, str] = {}

    for tbl_node in parsed.find_all(exp.Table):
        schema_part = (tbl_node.db or "").lower()
        if schema_part in ("pg_catalog", "information_schema", "chatbot"):
            raise SQLGuardError(f"Access to schema '{schema_part}' is forbidden.")
        tname = tbl_node.name.lower()
        if tname in cte_names:
            continue
        if catalog_tables and tname not in catalog_tables:
            raise SQLGuardError(f"Table '{tname}' is not in the allowed clinical catalog.")
        tables_used.add(tname)
        alias = (tbl_node.alias or tname).lower()
        alias_to_table[alias] = tname

    check_role_table_access(role, tables_used, security_tables=security_tables)
    rw = rewrites_out if rewrites_out is not None else []

    # View-lineage rule (B5): redirect covered base tables only via chatbot.catalog_view_sources lineage
    if not clinic_or_scope_explicit and catalog_tables and base_to_views:
        for tname in tables_used:
            if tname in base_to_views and base_to_views[tname]:
                view_name = base_to_views[tname][0]
                raise SQLGuardError(f"use {view_name} instead of {tname}")

    # Validate columns & block denylist
    if catalog_tables:
        all_valid_cols: set[str] = set()
        for tname in tables_used:
            ct = catalog_tables.get(tname)
            if ct:
                all_valid_cols.update(c.column_name.lower() for c in ct.columns if not c.is_sensitive)

        select_aliases = {a.alias.lower() for a in parsed.find_all(exp.Alias) if a.alias}
        for col in parsed.find_all(exp.Column):
            cname = col.name.lower()
            if cname in COLUMN_DENYLIST:
                raise SQLGuardError(f"Column '{cname}' is restricted and cannot be queried.")
            if cname in ALLOWED_SPECIAL_IDENTIFIERS:
                continue
            tbl_ref = (col.table or "").lower()
            if tbl_ref:
                if tbl_ref in cte_names:
                    continue
                target_tbl = alias_to_table.get(tbl_ref)
                if target_tbl and target_tbl in catalog_tables:
                    valid_set = {c.column_name.lower() for c in catalog_tables[target_tbl].columns if not c.is_sensitive}
                    if cname not in valid_set:
                        raise SQLGuardError(f"Column '{cname}' does not exist on table '{target_tbl}' (referenced as '{tbl_ref}.{cname}').")
            else:
                if cname not in select_aliases and all_valid_cols and cname not in all_valid_cols:
                    raise SQLGuardError(f"Column '{cname}' does not exist on any referenced table.")

    # Enforce clinic scope across EVERY SELECT (top-level, UNION/INTERSECT/EXCEPT, CTE, subqueries)
    # and run fail-closed verification pass.
    if allowed_clinic_ids:
        clinic_ref_cols = _clinic_ref_columns(catalog_tables, catalog_fks=catalog_fks)
        _enforce_clinic_scope(parsed, allowed_clinic_ids, catalog_tables, clinic_ref_cols)
        _verify_clinic_scope(parsed, allowed_clinic_ids, clinic_ref_cols, view_sources=view_sources)

    # B1.2: Rewrite unnecessary LEFT JOINs when include_missing is False
    if not include_missing:
        _rewrite_left_joins(parsed, rw)

    # B2.2: Enforce is_active = TRUE across SELECT, UNION, CTE, and subqueries
    if not include_inactive and catalog_tables:
        _enforce_is_active(parsed, catalog_tables, rw)

    # Enforce explicit baseline/visit stage filter on unified views that expose `stage`
    if record_scope in ("baseline", "visit") and catalog_tables:
        for sel in parsed.find_all(exp.Select):
            where_sql = sel.args["where"].sql(dialect="postgres").lower() if sel.args.get("where") else ""
            for tbl_node, join_node in _direct_select_tables(sel):
                tname = tbl_node.name.lower()
                ct = catalog_tables.get(tname)
                if not ct or ct.kind != "view":
                    continue
                if not any(c.column_name.lower() == "stage" for c in ct.columns):
                    continue
                alias = tbl_node.alias or tbl_node.name
                if f"{alias.lower()}.stage" in where_sql or "stage =" in where_sql or "stage=" in where_sql:
                    continue
                cond = exp.EQ(this=exp.column("stage", table=alias), expression=exp.Literal.string(record_scope))
                existing_where = sel.args.get("where")
                sel.set("where", exp.Where(this=_and_clause(existing_where.this if existing_where else None, cond)))
                where_sql = sel.args["where"].sql(dialect="postgres").lower()
                rw.append(f"Injected {alias}.stage = '{record_scope}'")

    # Rewrite COUNT(*) -> COUNT(DISTINCT pm.id) when counting patients across 1:N joins
    eff_root = patient_root or next(
        (t for t, ct in catalog_tables.items() if ct.kind == "patient_root"),
        "",
    )
    root_base = eff_root.split(".")[-1].lower()
    has_root = bool(root_base) and root_base in tables_used
    has_1n = bool(tables_used & one_to_many_tables)
    if counts_mode == "patients" and has_root and has_1n and isinstance(parsed, exp.Select):
        root_alias = next((al for al, tb in alias_to_table.items() if tb == root_base), root_base)
        for sel in parsed.find_all(exp.Select):
            sel_tables = {t.name.lower() for t, _ in _direct_select_tables(sel)}
            if root_base not in sel_tables:
                continue
            for cnt in sel.find_all(exp.Count):
                if isinstance(cnt.this, exp.Star):
                    cnt.set("this", exp.Distinct(expressions=[exp.column("id", table=root_alias)]))
                    rw.append(f"Rewrote COUNT(*) to COUNT(DISTINCT {root_alias}.id)")
                    logger.info("Rewrote COUNT(*) -> COUNT(DISTINCT %s.id) due to 1:N join", root_alias)

    # Enforce max_rows LIMIT & clean invalid SELECT DISTINCT + ORDER BY mismatches
    if isinstance(parsed, exp.Select):
        if parsed.args.get("distinct") and parsed.args.get("order"):
            sel_sqls = {e.sql(dialect="postgres").lower() for e in parsed.expressions}
            sel_aliases = {e.alias.lower() for e in parsed.expressions if getattr(e, "alias", None)}
            valid_orders = [
                o for o in parsed.args["order"].expressions
                if o.this.sql(dialect="postgres").lower() in sel_sqls
                or o.this.sql(dialect="postgres").lower() in sel_aliases
            ]
            if valid_orders:
                parsed.args["order"].set("expressions", valid_orders)
            else:
                parsed.set("order", None)
        if not parsed.args.get("limit"):
            parsed.set("limit", exp.Limit(expression=exp.Literal.number(settings.max_rows)))
    elif isinstance(parsed, exp.Union) and not parsed.args.get("limit"):
        parsed.set("limit", exp.Limit(expression=exp.Literal.number(settings.max_rows)))

    return parsed.sql(dialect="postgres")
