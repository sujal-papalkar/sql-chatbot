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

# Functions that sqlglot does not model as typed nodes (exp.Anonymous) are denied unless
# listed here. This blocks server/admin functions such as pg_ls_dir, pg_read_file,
# set_config, current_setting, dblink, lo_import and pg_terminate_backend.
ALLOWED_ANONYMOUS_FUNCTIONS = {
    "age", "date_part", "make_date", "make_interval", "to_date", "to_timestamp",
    "justify_interval", "justify_days", "isfinite",
    "split_part", "regexp_replace", "regexp_match", "position", "btrim", "ltrim", "rtrim",
    "translate", "format", "lpad", "rpad", "left", "right", "strpos", "replace",
    "string_to_array", "array_to_string", "array_length", "array_position", "cardinality",
    "unnest", "jsonb_array_elements_text", "json_array_elements_text", "jsonb_build_object",
    "json_build_object", "jsonb_agg", "json_agg", "jsonb_extract_path_text",
    "width_bucket", "percentile_cont", "percentile_disc", "mode", "div", "mod", "trunc",
    "similarity", "word_similarity", "unaccent", "bool_or", "bool_and", "every",
}

# Typed sqlglot nodes that expose server/session details and are never needed for clinical answers.
FORBIDDEN_FUNCTION_NODES = tuple(
    getattr(exp, name) for name in ("CurrentUser", "CurrentVersion", "CurrentSchema", "CurrentRole", "SessionUser")
    if hasattr(exp, name)
)

ALLOWED_SPECIAL_IDENTIFIERS = {
    "year", "month", "day", "hour", "minute", "second",
    "quarter", "dow", "doy", "epoch", "current_date", "now",
}


class SQLGuardError(Exception):
    pass


class SQLSchemaError(SQLGuardError):
    """A schema or syntax error that can be repaired within the same access scope."""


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
    fail_on_ambiguous: bool = False,
) -> dict[str, str]:
    """
    Determine which catalog tables carry a clinic reference column.
    Prefers `clinic_id`; excludes `transfer_from_*` and `*clinical*`; fails closed if ambiguous.
    """
    candidates_by_tbl: dict[str, list[str]] = {}
    clinic_target_tables: set[str] = set()

    for tname, ct in catalog_tables.items():
        tl = tname.lower()
        for col in ct.columns:
            cl = col.column_name.lower()
            if cl.startswith("transfer_from_") or "_clinical_" in cl or cl.startswith("clinical_"):
                continue
            if col.role == "clinic_ref" or cl == "clinic_id":
                candidates_by_tbl.setdefault(tl, [])
                if col.column_name not in candidates_by_tbl[tl]:
                    candidates_by_tbl[tl].append(col.column_name)
                if catalog_fks:
                    for fk in catalog_fks:
                        if fk.src_table.split(".")[-1].lower() == tl and fk.src_column.lower() == cl:
                            clinic_target_tables.add(fk.dst_table.split(".")[-1].lower())

    if catalog_fks and clinic_target_tables:
        for fk in catalog_fks:
            dst = fk.dst_table.split(".")[-1].lower()
            src = fk.src_table.split(".")[-1].lower()
            sc = fk.src_column.lower()
            if sc.startswith("transfer_from_") or "_clinical_" in sc or sc.startswith("clinical_"):
                continue
            if dst in clinic_target_tables and src in catalog_tables:
                candidates_by_tbl.setdefault(src, [])
                if fk.src_column not in candidates_by_tbl[src]:
                    candidates_by_tbl[src].append(fk.src_column)

    clinic_cols: dict[str, str] = {}
    for tl, cols in candidates_by_tbl.items():
        low_map = {c.lower(): c for c in cols}
        if "clinic_id" in low_map:
            clinic_cols[tl] = low_map["clinic_id"]
        elif len(cols) == 1:
            clinic_cols[tl] = cols[0]
        elif fail_on_ambiguous:
            raise SQLGuardError(f"Ambiguous clinic scope columns on '{tl}': {cols}")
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
            if not ct or not ct.is_active_col or ct.kind == "view":
                continue
            if join_node and (join_node.side or "").upper() == "LEFT" and ct.kind in ("lookup", "master"):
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
            rewrites_out.append(f"Injected {alias}.is_active = TRUE")


def _validate_semantic_sql(
    parsed: exp.Expression,
    catalog_tables: dict[str, CatalogTable],
    alias_to_table: dict[str, str],
    catalog_fks: list[CatalogFK] | None = None,
    patient_root: str | None = None,
) -> None:
    """Fix 7: Reject unverified view-to-lookup joins, ILIKE in ON, and unverified metadata joins, raw FK ID projections, and invalid category literals."""
    metadata_cols = {"hospital_id", "clinic_id", "created_by", "updated_by", "deleted_by", "physician_id", "user_id"}
    for sel in parsed.find_all(exp.Select):
        tbl_nodes = _direct_select_tables(sel)
        local_aliases = dict(alias_to_table)
        for tn, _ in tbl_nodes:
            local_aliases[(tn.alias or tn.name).lower()] = tn.name.lower()
        has_view = any(
            catalog_tables.get(tn.name.lower()) and catalog_tables[tn.name.lower()].kind == "view"
            for tn, _ in tbl_nodes
        )

        for _, join_node in tbl_nodes:
            if not join_node:
                continue
            j_tbl = join_node.this.name.lower()
            j_ct = catalog_tables.get(j_tbl)
            on_expr = join_node.args.get("on")
            if not on_expr:
                continue

            # 7b. Reject ILIKE/LIKE in JOIN ON clause
            if list(on_expr.find_all(exp.ILike, exp.Like)):
                # A misplaced text filter is a query-shape error, not an access violation: repair it.
                raise SQLSchemaError(
                    f"Do not use ILIKE/LIKE in JOIN ON for '{j_tbl}'; move text filters to WHERE."
                )

            is_lookup = bool(j_ct and j_ct.kind in {"lookup", "master"})
            verified_lookup = False
            if is_lookup:
                for term in _required_conjuncts(on_expr):
                    if not isinstance(term, exp.EQ) or not all(isinstance(side, exp.Column) for side in (term.left, term.right)):
                        continue
                    for src, dst in ((term.left, term.right), (term.right, term.left)):
                        verified_lookup |= any(
                            fk.src_table == local_aliases.get(src.table.lower())
                            and fk.dst_table == j_tbl == local_aliases.get(dst.table.lower())
                            and fk.src_column == src.name.lower() and fk.dst_column == dst.name.lower()
                            for fk in catalog_fks or []
                        )
            if has_view and is_lookup and j_tbl != patient_root and not verified_lookup:
                raise SQLGuardError(
                    f"Do not join unified view to lookup/master table '{j_tbl}' without a declared foreign key. "
                    "Use the view's columns if they already provide the requested value."
                )

            # Shared metadata values cannot connect fact rows.
            on_cols = [c.name.lower() for c in on_expr.find_all(exp.Column)]
            metadata_only = on_cols and all(c in metadata_cols or c == "id" for c in on_cols) and any(
                c in metadata_cols for c in on_cols
            )
            if metadata_only and not verified_lookup:
                raise SQLGuardError("A metadata-only join requires a verified foreign key to a lookup.")

    # 7d. Check string literals in WHERE against allowed_values when available
    for sel in parsed.find_all(exp.Select):
        where_node = sel.args.get("where")
        if not where_node:
            continue
        for node in where_node.find_all(exp.EQ, exp.ILike, exp.Like):
            left, right = node.this, node.expression
            if not (isinstance(left, exp.Column) and isinstance(right, exp.Literal) and right.is_string):
                continue
            raw_lit = right.this
            if raw_lit.startswith("<") and raw_lit.endswith(">"):
                continue
            tref = (left.table or "").lower()
            tname = alias_to_table.get(tref) if tref else None
            if not tname and len(alias_to_table) == 1:
                tname = next(iter(alias_to_table.values()))
            ct = catalog_tables.get(tname or "")
            if not ct:
                continue
            col_meta = next((c for c in ct.columns if c.column_name.lower() == left.name.lower()), None)
            if not col_meta or not col_meta.allowed_values:
                continue
            # Only enforce allowed_values on closed category/clinic enums or exact '=' predicates,
            # not ILIKE searches on open clinical labels (diseases, comorbidities, medicines, cities).
            if isinstance(node, (exp.ILike, exp.Like)) and col_meta.role not in ("category", "clinic_ref"):
                continue
            probe = raw_lit.strip("%_ ").lower()
            if not probe:
                continue
            allowed_low = [str(v).lower() for v in col_meta.allowed_values]
            if isinstance(node, exp.EQ):
                ok = probe in allowed_low
                if not ok:
                    # A person name may differ only by a title ("Arvind Sharma" vs "Dr. Arvind Sharma").
                    # Bind it to the stored value only when exactly one value matches.
                    same = [
                        str(v) for v in col_meta.allowed_values
                        if _TITLE_PREFIX.sub("", str(v)).strip().lower() == _TITLE_PREFIX.sub("", probe).strip()
                    ]
                    if len(same) == 1:
                        right.replace(exp.Literal.string(same[0]))
                        ok = True
            else:
                ok = any(probe in av for av in allowed_low)
            if not ok:
                raise SQLGuardError(
                    f"Value '{raw_lit}' does not match any indexed value in {ct.table_name}.{col_meta.column_name}. "
                    f"Valid values include: {col_meta.allowed_values[:15]}"
                )

    for predicate in parsed.find_all(exp.Like, exp.ILike, exp.Lower, exp.Upper, exp.Trim):
        column = predicate.this
        if not isinstance(column, exp.Column):
            continue
        table = catalog_tables.get(alias_to_table.get(column.table.lower(), ""))
        if table is None:
            continue
        metadata = next((c for c in table.columns if c.column_name == column.name.lower()), None)
        if metadata and (
            metadata.is_array or re.match(r"^(?:smallint|integer|bigint|numeric|decimal|boolean|date|timestamp|uuid)\b", metadata.data_type.lower())
        ):
            operation = "text pattern operator" if isinstance(predicate, (exp.Like, exp.ILike)) else "text function"
            raise SQLSchemaError(f"A {operation} was applied to a non-text catalog field. Use a type-compatible expression.")

    # 7e. Reject bare *_id FK columns in SELECT when catalog_fks maps them to a lookup/master table
    if catalog_fks:
        fk_lookup_map: dict[tuple[str, str], str] = {}
        for fk in catalog_fks:
            dst = fk.dst_table.split(".")[-1].lower()
            dst_ct = catalog_tables.get(dst)
            if dst_ct and dst_ct.kind in ("lookup", "master"):
                fk_lookup_map[(fk.src_table.split(".")[-1].lower(), fk.src_column.lower())] = dst

        skip_ids = metadata_cols | {"id", "patient_id", "visit_id"}
        fk_errors: list[str] = []
        for sel in parsed.find_all(exp.Select):
            local_aliases = dict(alias_to_table)
            for tn, _ in _direct_select_tables(sel):
                local_aliases[(tn.alias or tn.name).lower()] = tn.name.lower()
            for expr_item in sel.expressions:
                col_node = expr_item.this if isinstance(expr_item, exp.Alias) else expr_item
                if not isinstance(col_node, exp.Column):
                    continue
                cl = col_node.name.lower()
                if cl in skip_ids:
                    continue
                tref = (col_node.table or "").lower()
                src_tbl = local_aliases.get(tref) if tref else (next(iter(local_aliases.values())) if len(local_aliases) == 1 else None)
                if not src_tbl:
                    continue
                dst_tbl = fk_lookup_map.get((src_tbl, cl))
                if not dst_tbl:
                    continue
                src_ct = catalog_tables.get(src_tbl)
                col_meta = next((c for c in src_ct.columns if c.column_name.lower() == cl), None) if src_ct else None
                stem = cl[:-3] if cl.endswith("_id") else cl
                if col_meta and col_meta.is_array:
                    fk_errors.append(
                        f"Do not select raw FK array column '{src_tbl}.{cl}' — instead use LEFT JOIN LATERAL "
                        f"(SELECT STRING_AGG(DISTINCT x.name, ', ' ORDER BY x.name) AS {stem} FROM {dst_tbl} x "
                        f"WHERE x.id = ANY({tref or src_tbl}.{cl}) AND x.is_active = TRUE) ON TRUE."
                    )
                else:
                    fk_errors.append(
                        f"Do not select raw FK column '{src_tbl}.{cl}' — instead LEFT JOIN {dst_tbl} "
                        f"ON {tref or src_tbl}.{cl} = {dst_tbl}.id AND {dst_tbl}.is_active = TRUE and select {dst_tbl}.name AS {stem}."
                    )
        if fk_errors:
            raise SQLSchemaError("\n".join(fk_errors))


def _required_conjuncts(expression: exp.Expression | None):
    if isinstance(expression, exp.Paren):
        yield from _required_conjuncts(expression.this)
    elif isinstance(expression, exp.And):
        yield from _required_conjuncts(expression.left)
        yield from _required_conjuncts(expression.right)
    elif expression is not None:
        yield expression


def _scoped_equality(node: exp.Expression):
    if isinstance(node, exp.EQ):
        left, right = node.left, node.right
        if isinstance(left, exp.Literal):
            left, right = right, left
        if isinstance(left, exp.Column) and isinstance(right, exp.Literal):
            return left, right
    if isinstance(node, exp.In) and isinstance(node.this, exp.Column) and len(node.expressions) == 1:
        value = node.expressions[0]
        if isinstance(value, exp.Literal):
            return node.this, value
    return None


def _validate_required_patient(
    parsed: exp.Expression,
    catalog_tables: dict[str, CatalogTable],
    patient_root: str,
    patient_id: int,
) -> None:
    if isinstance(parsed, exp.Union):
        for branch in (parsed.left, parsed.right):
            _validate_required_patient(branch, catalog_tables, patient_root, patient_id)
        return
    if isinstance(parsed, (exp.Paren, exp.Subquery)):
        _validate_required_patient(parsed.this, catalog_tables, patient_root, patient_id)
        return
    if not isinstance(parsed, exp.Select):
        raise SQLSchemaError("Could not verify the requested patient scope.")
    tables = _direct_select_tables(parsed)
    root_name = patient_root.rsplit(".", 1)[-1].lower()
    anchors: set[tuple[str, str]] = set()
    for table, join in tables:
        if join is not None and (join.side or "").upper() in {"LEFT", "RIGHT", "FULL"}:
            continue
        metadata = catalog_tables.get(table.name.lower())
        if metadata is None:
            continue
        for column in metadata.columns:
            name = column.column_name.lower()
            if name == "patient_id" or (table.name.lower() == root_name and column.is_pk):
                anchors.add(((table.alias or table.name).lower(), name))

    where = parsed.args.get("where")
    for condition in _required_conjuncts(where.this if where else None):
        match = _scoped_equality(condition)
        if match:
            column, value = match
            name = column.name.lower()
            is_anchor = (
                (column.table.lower(), name) in anchors
                if column.table
                else sum(1 for _, anchor_name in anchors if anchor_name == name) == 1
            )
            if is_anchor and str(value.this) == str(patient_id):
                return
    raise SQLSchemaError("The SQL must constrain the result to the resolved patient ID in WHERE.")


_TITLE_PREFIX = re.compile(r"^\s*(?:dr|doctor|vaidya|prof|mr|mrs|ms)\.?\s+", re.IGNORECASE)


def _reject_overlapping_fact_joins(
    parsed: exp.Expression, catalog: dict[str, CatalogTable], view_sources: dict[str, set[str]],
) -> None:
    for select in parsed.find_all(exp.Select):
        sources = _direct_select_tables(select)
        present = {table.name.lower() for table, _ in sources}
        for view in present & view_sources.keys():
            for source in present & view_sources[view]:
                if catalog.get(source) is None or catalog[source].kind != "table":
                    continue
                for table, join in sources:
                    if table.name.lower() not in {view, source} or join is None:
                        continue
                    predicate = join.args.get("on")
                    if not predicate:
                        continue
                    fields = {column.name.lower() for column in predicate.find_all(exp.Column)}
                    if "patient_id" in fields and fields <= {"id", "patient_id"}:
                        source_columns = {c.column_name.lower() for c in catalog[source].columns}
                        one_row = (
                            f" {source} can hold several rows per patient: add {source}.is_primary = TRUE "
                            "to keep one row each."
                            if "is_primary" in source_columns else ""
                        )
                        raise SQLSchemaError(
                            f"The SQL joins overlapping fact sources {view} and {source} by patient only; "
                            f"{view} is built from {source}, so rows repeat. Remove {view} and read the needed "
                            f"columns from {source} joined to the patient table by patient_id, or use {view} "
                            f"alone if it already has every needed field.{one_row}"
                        )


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
    standalone_question: str = "",
    rewrites_out: list[str] | None = None,
    required_patient_id: int | None = None,
) -> str:
    raw = (sql or "").strip()
    if not raw:
        raise SQLSchemaError("Empty SQL query.")

    if "--" in raw or "/*" in raw:
        raise SQLGuardError("SQL comments are not allowed.")

    upper = raw.upper()
    for kw in BANNED_KEYWORDS:
        if kw in upper:
            raise SQLGuardError(f"Blocked keyword/schema in SQL: {kw}")

    try:
        statements = sqlglot.parse(raw, read="postgres")
    except Exception as exc:
        raise SQLSchemaError(f"SQL syntax error: {exc}") from exc

    if len(statements) != 1 or statements[0] is None:
        raise SQLGuardError("Exactly one SQL statement is allowed.")

    parsed = statements[0]
    if not isinstance(parsed, (exp.Select, exp.Union)):
        raise SQLGuardError("Only SELECT (or WITH ... SELECT / UNION) statements are allowed.")

    for forbidden in (exp.Insert, exp.Update, exp.Delete, exp.Drop, exp.Create, exp.Alter, exp.Command):
        if list(parsed.find_all(forbidden)):
            raise SQLGuardError(f"Forbidden SQL operation: {forbidden.__name__}")

    # Deny-by-default for functions sqlglot does not recognise (server/admin functions).
    for fn in parsed.find_all(exp.Anonymous):
        fname = str(fn.this or "").split(".")[-1].lower()
        if fname not in ALLOWED_ANONYMOUS_FUNCTIONS:
            raise SQLGuardError(f"Function '{fname}' is not allowed in clinical queries.")
    if FORBIDDEN_FUNCTION_NODES:
        for node in parsed.find_all(*FORBIDDEN_FUNCTION_NODES):
            raise SQLGuardError(f"Function '{node.sql(dialect='postgres')}' is not allowed in clinical queries.")

    # Block SELECT *
    for star in parsed.find_all(exp.Star):
        if not isinstance(star.parent, exp.Count):
            raise SQLGuardError("SELECT * is not allowed; specify explicit columns.")

    # Block CROSS JOIN
    for j in parsed.find_all(exp.Join):
        if (j.kind or "").upper() == "CROSS":
            raise SQLSchemaError("CROSS JOIN is not allowed.")
        if not j.args.get("on") and not j.args.get("using") and (j.side or "").upper() != "NATURAL":
            raise SQLSchemaError("JOIN without ON condition is not allowed.")

    # Collect referenced tables & aliases (excluding CTE names)
    cte_names = {cte.alias_or_name.lower() for cte in parsed.find_all(exp.CTE) if cte.alias_or_name}
    tables_used: set[str] = set()
    alias_to_table: dict[str, str] = {}

    for tbl_node in parsed.find_all(exp.Table):
        schema_part = (tbl_node.db or "").lower()
        if schema_part in ("pg_catalog", "information_schema", "chatbot"):
            raise SQLGuardError(f"Access to schema '{schema_part}' is forbidden.")
        tname = tbl_node.name.lower()
        if tname in cte_names and not schema_part:
            continue
        if catalog_tables and tname not in catalog_tables:
            raise SQLGuardError(f"Table '{tname}' is not in the allowed clinical catalog.")
        catalog_table = catalog_tables.get(tname)
        if catalog_table is not None and schema_part and schema_part != catalog_table.schema_name.lower():
            raise SQLGuardError("Table schema does not match the authorized clinical catalog.")
        tables_used.add(tname)
        alias = (tbl_node.alias or tname).lower()
        alias_to_table[alias] = tname

    check_role_table_access(role, tables_used, security_tables=security_tables)
    rw = rewrites_out if rewrites_out is not None else []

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
                        raise SQLSchemaError(
                            f"Column '{cname}' does not exist on table '{target_tbl}' (referenced as '{tbl_ref}.{cname}'). "
                            f"Its columns are: {', '.join(sorted(valid_set))}. Use only these."
                        )
            else:
                if cname not in select_aliases and all_valid_cols and cname not in all_valid_cols:
                    raise SQLSchemaError(f"Column '{cname}' does not exist on any referenced table.")

    # Fix 7: Semantic guard before execution
    if catalog_tables:
        _validate_semantic_sql(
            parsed, catalog_tables, alias_to_table,
            catalog_fks=catalog_fks, patient_root=patient_root,
        )
        _reject_overlapping_fact_joins(parsed, catalog_tables, view_sources or {})

    # Enforce clinic scope across EVERY SELECT (top-level, UNION/INTERSECT/EXCEPT, CTE, subqueries)
    # and run fail-closed verification pass.
    if allowed_clinic_ids:
        clinic_ref_cols = _clinic_ref_columns(catalog_tables, catalog_fks=catalog_fks, fail_on_ambiguous=True)
        _enforce_clinic_scope(parsed, allowed_clinic_ids, catalog_tables, clinic_ref_cols)
        _verify_clinic_scope(parsed, allowed_clinic_ids, clinic_ref_cols, view_sources=view_sources)

    if required_patient_id is not None:
        _validate_required_patient(parsed, catalog_tables, patient_root, required_patient_id)

    # B2.2: Enforce is_active = TRUE across SELECT, UNION, CTE, and subqueries
    if not include_inactive and catalog_tables:
        _enforce_is_active(parsed, catalog_tables, rw)

    # Enforce explicit baseline/visit stage filter on unified views that expose `stage`
    if record_scope in ("baseline", "visit") and catalog_tables:
        for sel in parsed.find_all(exp.Select):
            for tbl_node, join_node in _direct_select_tables(sel):
                tname = tbl_node.name.lower()
                ct = catalog_tables.get(tname)
                if not ct or ct.kind != "view":
                    continue
                if not any(c.column_name.lower() == "stage" for c in ct.columns):
                    continue
                alias = tbl_node.alias or tbl_node.name
                where = sel.args.get("where")
                # On the optional side of a LEFT JOIN the filter belongs in ON; in WHERE it
                # would silently drop every row that has no match.
                optional_on = (
                    join_node.args.get("on")
                    if join_node is not None and (join_node.side or "").upper() == "LEFT" else None
                )
                stage_values = {
                    str(value.this).lower()
                    for clause in (where.this if where else None, optional_on)
                    for predicate in _required_conjuncts(clause)
                    if (equality := _scoped_equality(predicate))
                    for column, value in (equality,)
                    if column.name.lower() == "stage"
                    and (column.table.lower() == alias.lower() or (not column.table and len(_direct_select_tables(sel)) == 1))
                }
                if stage_values and stage_values != {record_scope}:
                    raise SQLSchemaError("The SQL uses a contradictory baseline or visit filter.")
                if stage_values:
                    continue
                cond = exp.EQ(this=exp.column("stage", table=alias), expression=exp.Literal.string(record_scope))
                if optional_on is not None:
                    join_node.set("on", _and_clause(optional_on, cond))
                else:
                    existing_where = sel.args.get("where")
                    sel.set("where", exp.Where(this=_and_clause(existing_where.this if existing_where else None, cond)))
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

    limit = parsed.args.get("limit")
    if limit is None:
        parsed.set("limit", exp.Limit(expression=exp.Literal.number(settings.max_rows)))
    elif isinstance(limit, exp.Limit):
        value = limit.expression
        if not isinstance(value, exp.Literal) or not value.is_int or int(value.this) < 0:
            raise SQLSchemaError("LIMIT must be a non-negative integer.")
        if int(value.this) > settings.max_rows:
            limit.set("expression", exp.Literal.number(settings.max_rows))
            rw.append("Capped result size at the configured row limit.")
    else:
        raise SQLSchemaError("Use LIMIT with a non-negative integer.")

    return parsed.sql(dialect="postgres")
