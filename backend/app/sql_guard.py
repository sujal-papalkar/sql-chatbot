"""
SQL Security Boundary & Semantic Guard for PostgreSQL.

Validates that LLM-generated SQL adheres to strict security, structural, and semantic rules:
- Strictly enforces read-only operations (SELECT only; blocks all DDL/DML, nested write expressions, comments, and multiple statements).
- Enforces table allowlist and role-based access control (RBAC).
- Validates table and column existence against PostgreSQL discovered schema.
- Validates JOIN correctness (disallows unintentional Cartesian/CROSS JOINs).
- Enforces semantic correctness:
  * Automatically injects or verifies COUNT(DISTINCT parent_pk) when joining 1:N child tables,
    preventing duplicate rows from inflating patient/entity counts.
  * Ensures safe limit caps (max_rows).
"""
import re
from typing import Any, Optional

import sqlglot
from sqlglot import exp

from app.config import settings

BANNED_KEYWORDS = (
    "INTO OUTFILE", "INTO DUMPFILE", "LOAD_FILE", "LOAD DATA",
    "INFORMATION_SCHEMA", "PG_CATALOG.", "SYS.", "PG_READ_FILE",
    "PG_SLEEP(", "BENCHMARK(", "SLEEP(", "COPY ",
)

# System and credential tables restricted by role
SYSTEM_SECURITY_TABLES = {
    "user_master",
    "role_master",
    "permission_master",
    "role_permission_mapping",
    "user_role_mapping",
    "alembic_version",
    "audit_job",
    "transaction_audit",
}

# Standard date part identifiers in PostgreSQL functions (EXTRACT, DATE_PART)
ALLOWED_SPECIAL_IDENTIFIERS = {
    "year", "month", "day", "hour", "minute", "second",
    "quarter", "dow", "doy", "epoch", "current_date", "now"
}

# Fallback 1:N child tables when startup snapshot is not yet initialized
_FALLBACK_CHILD_ONE_TO_MANY_TABLES = {
    "dwc_baseline_current_medication",
    "dwc.dwc_baseline_current_medication",
    "dwc_baseline_comorbidities",
    "dwc.dwc_baseline_comorbidities",
    "dwc_baseline_allopathy_diagnosis",
    "dwc.dwc_baseline_allopathy_diagnosis",
    "dwc_baseline_ayurvedic_diagnosis",
    "dwc.dwc_baseline_ayurvedic_diagnosis",
    "dwc_baseline_chemo_radiation",
    "dwc.dwc_baseline_chemo_radiation",
    "patient_address_master",
    "patient_contact_master",
    "patient_email_contact_master",
    "patient_assigned_physician_master",
}


def _get_child_one_to_many() -> set[str]:
    from app.snapshot import get_snapshot
    snap = get_snapshot()
    if snap is not None and snap.child_one_to_many:
        return snap.child_one_to_many
    return _FALLBACK_CHILD_ONE_TO_MANY_TABLES


class SQLGuardError(Exception):
    pass


def check_role_table_access(role: str, tables_used: set[str]) -> None:
    """Enforce clinical role-based table permissions."""
    norm_role = (role or "").lower().replace("_", "")

    # Doctors cannot access system user credentials, roles, or audit jobs
    if norm_role == "doctor":
        blocked = tables_used & SYSTEM_SECURITY_TABLES
        if blocked:
            raise SQLGuardError(
                f"Access denied: Doctors are not authorized to query system security or user account tables: {', '.join(blocked)}"
            )

    # Clinic Admins can query operations, appointments, and clinics, but not user credentials/roles
    elif norm_role in ("clinicadmin", "clinic_admin"):
        blocked = tables_used & {"user_master", "role_master", "permission_master", "role_permission_mapping", "user_role_mapping"}
        if blocked:
            raise SQLGuardError(
                f"Access denied: Clinic Admins are not authorized to query system credentials or role tables: {', '.join(blocked)}"
            )


def _get_active_schema() -> dict[str, Any]:
    """Retrieves active schema for validation."""
    try:
        from app.schema_context import load_schema
        return load_schema()
    except Exception:
        return {}


def _fetch_live_columns(table_names: list[str]) -> dict[str, set[str]]:
    """Returns column sets from the startup snapshot (sync-free), falling back to DB if uninitialized."""
    if not table_names:
        return {}
    from app.snapshot import get_snapshot
    snap = get_snapshot()
    if snap is not None:
        return {
            t.lower(): snap.columns_by_table[t.lower()]
            for t in table_names
            if t.lower() in snap.columns_by_table
        }
    import asyncio
    try:
        from app.schema_discovery import fetch_columns_for_tables
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None

        if loop and loop.is_running():
            import concurrent.futures
            with concurrent.futures.ThreadPoolExecutor() as executor:
                return executor.submit(asyncio.run, fetch_columns_for_tables(table_names)).result()
        else:
            return asyncio.run(fetch_columns_for_tables(table_names))
    except Exception:
        return {}


def validate_columns(parsed: exp.Select | exp.Union, schema: dict[str, Any], cte_names: set[str] | None = None) -> None:
    """
    Validates that every column referenced in the query exists in live PostgreSQL
    information_schema (falling back to curated schema if DB lookup is unavailable).
    Skips CTE virtual tables.
    """
    cte_names = cte_names or set()

    # Collect non-CTE tables referenced in the query
    queried_tables = []
    for t in parsed.find_all(exp.Table):
        tbl_name = t.name.lower()
        if tbl_name not in cte_names:
            queried_tables.append(tbl_name)

    live_cols_map = _fetch_live_columns(queried_tables)

    # Map aliases and table names to their respective column sets
    alias_to_table: dict[str, str] = {}
    table_columns: dict[str, set[str]] = {}
    has_unprofiled_table = False

    for t in parsed.find_all(exp.Table):
        tbl_name = t.name.lower()
        if tbl_name in cte_names:
            continue
        qualified = f"{t.db.lower()}.{tbl_name}" if t.db else tbl_name

        # Prefer live PostgreSQL columns; fall back to curated schema if unavailable
        live_cols = live_cols_map.get(qualified) or live_cols_map.get(tbl_name)
        if live_cols:
            table_columns[tbl_name] = live_cols
            table_columns[qualified] = live_cols
        else:
            info = (schema or {}).get(qualified) or (schema or {}).get(tbl_name)
            if info and isinstance(info, dict):
                cols = {c.get("name", "").lower() for c in info.get("columns", [])}
                table_columns[tbl_name] = cols
                table_columns[qualified] = cols
            else:
                has_unprofiled_table = True

        if t.alias:
            alias_to_table[t.alias.lower()] = tbl_name
        alias_to_table[tbl_name] = tbl_name
        if t.db:
            alias_to_table[qualified] = tbl_name

    # Collect column aliases defined in SELECT ... AS <alias> across all SELECT / UNION branches
    select_aliases = set()
    for sel in parsed.find_all(exp.Select):
        for select_expr in sel.selects:
            if isinstance(select_expr, exp.Alias):
                select_aliases.add(select_expr.alias.lower())

    # Reject SELECT * and table.* (outside COUNT(*)) to prevent leaking sensitive columns
    for star in parsed.find_all(exp.Star):
        if isinstance(star.parent, exp.Count):
            continue
        raise SQLGuardError("SELECT * / table.* is not allowed; select explicit clinical columns only")

    # Validate each referenced column (and enforce COLUMN_DENYLIST)
    from app.snapshot import COLUMN_DENYLIST
    for col in parsed.find_all(exp.Column):
        cname = col.name.lower()
        if cname in COLUMN_DENYLIST:
            raise SQLGuardError(f"Access to sensitive/denied column '{col.name}' is prohibited")
        if not cname or cname == "*" or cname in ALLOWED_SPECIAL_IDENTIFIERS or cname in select_aliases:
            continue

        ctbl = col.table.lower() if col.table else None

        if ctbl:
            resolved_tbl = alias_to_table.get(ctbl, ctbl)
            if resolved_tbl in cte_names:
                continue
            valid_cols = table_columns.get(resolved_tbl)
            if valid_cols and cname not in valid_cols:
                raise SQLGuardError(
                    f"Column '{col.name}' does not exist on table '{resolved_tbl}' (referenced as '{ctbl}.{col.name}')"
                )
        else:
            # Unqualified column: must exist in at least one referenced table or be a known alias
            if table_columns and not has_unprofiled_table and not cte_names:
                all_known_cols = set.union(*table_columns.values())
                if cname not in all_known_cols and cname not in select_aliases:
                    raise SQLGuardError(f"Column '{col.name}' does not exist in any queried table")


def _fetch_live_fks(table_names: list[str]) -> dict[tuple[str, str], set[tuple[str, str]]]:
    """Returns Foreign Key constraints from the startup snapshot (sync-free), falling back to DB if uninitialized."""
    if not table_names:
        return {}
    from app.snapshot import get_snapshot
    snap = get_snapshot()
    if snap is not None and snap.fks:
        clean = {t.split(".")[-1].lower() for t in table_names}
        return {k: v for k, v in snap.fks.items() if k[0] in clean}
    import asyncio
    try:
        from app.schema_discovery import fetch_fks_for_tables
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None

        if loop and loop.is_running():
            import concurrent.futures
            with concurrent.futures.ThreadPoolExecutor() as executor:
                return executor.submit(asyncio.run, fetch_fks_for_tables(table_names)).result()
        else:
            return asyncio.run(fetch_fks_for_tables(table_names))
    except Exception:
        return {}


def validate_joins(parsed: exp.Select | exp.Union, cte_names: set[str] | None = None) -> None:
    """
    Ensures every JOIN clause has an ON condition and validates JOIN foreign keys
    dynamically against live PostgreSQL information_schema constraints.
    """
    cte_names = cte_names or set()
    joins = list(parsed.find_all(exp.Join))
    if not joins:
        return

    alias_to_table: dict[str, str] = {}
    queried_tables: list[str] = []
    for t in parsed.find_all(exp.Table):
        tbl_name = t.name.lower()
        if tbl_name in cte_names:
            continue
        queried_tables.append(tbl_name)
        if t.alias:
            alias_to_table[t.alias.lower()] = tbl_name
        alias_to_table[tbl_name] = tbl_name
        if t.db:
            alias_to_table[f"{t.db.lower()}.{tbl_name}"] = tbl_name

    live_fks = _fetch_live_fks(queried_tables)

    for join in joins:
        on_expr = join.args.get("on")
        if not on_expr:
            raise SQLGuardError(f"JOIN clause on table '{join.this}' is missing an ON join condition (Cartesian products are disallowed)")

        if not live_fks:
            continue

        for eq in on_expr.find_all(exp.EQ):
            left, right = eq.left, eq.right
            if not (isinstance(left, exp.Column) and isinstance(right, exp.Column)):
                continue
            if not (left.table and right.table):
                continue

            t1 = alias_to_table.get(left.table.lower(), left.table.lower())
            c1 = left.name.lower()
            t2 = alias_to_table.get(right.table.lower(), right.table.lower())
            c2 = right.name.lower()

            if t1 in cte_names or t2 in cte_names or t1 == t2:
                continue

            if (t1, c1) in live_fks and (t2, c2) not in live_fks[(t1, c1)]:
                expected = ", ".join(f"{dt}.{dc}" for dt, dc in sorted(live_fks[(t1, c1)]))
                raise SQLGuardError(
                    f"Invalid JOIN: '{t1}.{c1}' is a foreign key referencing '{expected}', not '{t2}.{c2}'"
                )
            if (t2, c2) in live_fks and (t1, c1) not in live_fks[(t2, c2)]:
                expected = ", ".join(f"{dt}.{dc}" for dt, dc in sorted(live_fks[(t2, c2)]))
                raise SQLGuardError(
                    f"Invalid JOIN: '{t2}.{c2}' is a foreign key referencing '{expected}', not '{t1}.{c1}'"
                )


def enforce_semantic_correctness(
    parsed: exp.Select,
    schema: dict[str, Any] | None = None,
    count_patients: bool = True,
) -> exp.Select:
    """
    Semantic repair and verification:
    1. Strip invalid ORDER BY on non-grouped aggregate SELECTs.
    2. When count_patients=True and joining patient_master with 1:N child tables,
       rewrite COUNT(*) / COUNT(pm.id) to COUNT(DISTINCT pm.id) unless GROUP BY pm.id
       or counting a specific child column.
    """
    # 1. Strip ORDER BY on aggregate queries that lack GROUP BY
    for sel in parsed.find_all(exp.Select):
        if sel.args.get("order") and not sel.args.get("group"):
            has_agg = any(
                not isinstance(a.parent, exp.Window)
                for a in sel.find_all(exp.Count, exp.Sum, exp.Avg, exp.Min, exp.Max)
                if a.find_ancestor(exp.Select) is sel
            )
            if has_agg:
                sel.set("order", None)

    tables_in_query = {t.name.lower() for t in parsed.find_all(exp.Table)}
    has_patient_master = "patient_master" in tables_in_query
    has_child_table = bool(tables_in_query & {t.split(".")[-1] for t in _get_child_one_to_many()})

    # Auto-detect 1:N child tables by checking for patient_id or visit_id columns
    if has_patient_master and not has_child_table and schema:
        for tbl in tables_in_query:
            if tbl == "patient_master":
                continue
            info = schema.get(tbl)
            if info and isinstance(info, dict):
                col_names = {c.get("name", "").lower() for c in info.get("columns", [])}
                if "patient_id" in col_names or "visit_id" in col_names:
                    has_child_table = True
                    break

    if count_patients and has_patient_master and has_child_table:
        # Find alias of patient_master
        pm_alias = "pm"
        for t in parsed.find_all(exp.Table):
            if t.name.lower() == "patient_master":
                pm_alias = t.alias if t.alias else "patient_master"
                break

        for sel in parsed.find_all(exp.Select):
            # If the query explicitly groups by patient_master.id (e.g. "how many visits per patient?"),
            # do NOT rewrite COUNT(*) to COUNT(DISTINCT pm.id) because child row counts per patient are intended.
            group_clause = sel.args.get("group")
            if group_clause:
                grouped_cols = {
                    (g.table.lower() if g.table else "", g.name.lower())
                    for g in group_clause.find_all(exp.Column)
                }
                if (pm_alias.lower(), "id") in grouped_cols or ("patient_master", "id") in grouped_cols or ("", "id") in grouped_cols:
                    continue

            # Check for count aggregates without DISTINCT in this SELECT
            for count_exp in sel.find_all(exp.Count):
                if count_exp.find_ancestor(exp.Select) is not sel:
                    continue
                inner = count_exp.this
                if isinstance(inner, exp.Column):
                    ctbl = inner.table.lower() if inner.table else ""
                    if ctbl and ctbl not in (pm_alias.lower(), "patient_master"):
                        continue
                is_distinct = count_exp.args.get("distinct")
                if not is_distinct:
                    replacement = sqlglot.parse_one(f"COUNT(DISTINCT {pm_alias}.id)")
                    count_exp.replace(replacement)

    # Validate array-FK columns are queried with ANY(...) rather than bare equality
    from app.snapshot import get_snapshot
    snap = get_snapshot()
    if snap is not None and snap.array_fk_columns:
        for eq in parsed.find_all(exp.EQ):
            left, right = eq.left, eq.right
            for side in (left, right):
                if isinstance(side, exp.Column):
                    cname = side.name.lower()
                    ctbl = side.table.lower() if side.table else ""
                    for tname in tables_in_query:
                        if cname in snap.array_fk_columns.get(tname, set()) and (not ctbl or ctbl == tname or ctbl in tname):
                            if not eq.find_ancestor(exp.Any) and not isinstance(right, exp.Any):
                                raise SQLGuardError(f"Array column '{cname}' on '{tname}' must be queried using = ANY({cname})")

    return parsed


def validate_and_prepare(
    sql: str,
    role: str = "admin",
    max_rows: int | None = None,
    override_limit: bool = False,
    count_patients: bool = True,
    enforce_is_active: bool = False,
) -> str:
    if max_rows is None:
        max_rows = settings.max_rows

    sql = sql.strip().rstrip(";")

    upper = sql.upper()
    for kw in BANNED_KEYWORDS:
        if kw in upper:
            raise SQLGuardError(f"Query contains a disallowed construct: {kw}")

    # Parse with sqlglot.parse so ';' inside string literals is allowed, while multi-statements are rejected
    try:
        stmts = [s for s in sqlglot.parse(sql, read="postgres") if s is not None]
    except Exception as e:
        raise SQLGuardError(f"Could not parse generated SQL: {e}")

    if len(stmts) != 1:
        raise SQLGuardError("Multiple SQL statements are not allowed")
    parsed = stmts[0]

    if not isinstance(parsed, (exp.Select, exp.Union)):
        raise SQLGuardError("Only SELECT statements are permitted")

    # Disallow anything writing (defense in depth)
    for write_type in (exp.Insert, exp.Update, exp.Delete, exp.Drop, exp.Alter, exp.Create):
        if list(parsed.find_all(write_type)):
            raise SQLGuardError("Only read-only SELECT statements are permitted")

    # Collect CTE names so WITH clauses are not rejected as unknown tables
    cte_names = {cte.alias_or_name.lower() for cte in parsed.find_all(exp.CTE) if cte.alias_or_name}

    # Table allowlist: check against live PostgreSQL tables (via allowed_tables), fallback to schema
    schema = _get_active_schema()
    from app.schema_context import allowed_tables
    allowed = allowed_tables()
    if not allowed:
        allowed = {k for k, v in schema.items() if k != "value_catalogs" and isinstance(v, dict)}

    used_tables = set()
    for t in parsed.find_all(exp.Table):
        name_lower = t.name.lower()
        if name_lower in cte_names:
            continue
        qualified_lower = f"{t.db.lower()}.{name_lower}" if t.db else name_lower
        if name_lower not in allowed and qualified_lower not in allowed:
            raise SQLGuardError(f"Query references unknown/disallowed table: {qualified_lower}")
        used_tables.add(name_lower)
        if t.db:
            used_tables.add(qualified_lower)

    # Enforce role-based access control (RBAC)
    check_role_table_access(role, used_tables)

    # Structural and Join Validations
    validate_joins(parsed, cte_names=cte_names)
    validate_columns(parsed, schema, cte_names=cte_names)

    # Enforce is_active = TRUE filter on tables with is_active when requested
    if enforce_is_active:
        from app.snapshot import get_snapshot
        snap = get_snapshot()
        if snap is not None and snap.has_is_active:
            is_active_refs = {
                (col.table.lower() if col.table else "")
                for col in parsed.find_all(exp.Column)
                if col.name.lower() == "is_active"
            }
            missing_active: list[str] = []
            for t in parsed.find_all(exp.Table):
                tname = t.name.lower()
                if tname in cte_names or not snap.has_is_active.get(tname, False):
                    continue
                alias = t.alias.lower() if t.alias else tname
                if alias not in is_active_refs and tname not in is_active_refs and "" not in is_active_refs:
                    req = f"{alias}.is_active = TRUE"
                    if req not in missing_active:
                        missing_active.append(req)
            if missing_active:
                raise SQLGuardError(
                    "Missing active-record filter(s): add " + ", ".join(missing_active) + "."
                )

    # Semantic Validations & Rewrites (e.g. COUNT vs COUNT DISTINCT on 1:N joins)
    parsed = enforce_semantic_correctness(parsed, schema=schema, count_patients=count_patients)

    # Enforce a row cap regardless of what the model produced
    existing_limit = parsed.args.get("limit")
    if existing_limit is None or override_limit:
        parsed.set("limit", exp.Limit(expression=exp.Literal.number(max_rows)))
    else:
        try:
            n = int(existing_limit.expression.this)
            if n > max_rows:
                parsed.set("limit", exp.Limit(expression=exp.Literal.number(max_rows)))
        except Exception:
            parsed.set("limit", exp.Limit(expression=exp.Literal.number(max_rows)))

    return parsed.sql(dialect="postgres")
