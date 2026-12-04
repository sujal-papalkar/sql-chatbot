"""
Deterministic pre-SQL patient identity resolution & disambiguation.
Fully driven by catalog metadata (patient_root, column roles: identifier/name_part/address, and FKs).
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from app.conversation.models import PendingOption
from app.core.config import settings
from app.core.db import get_pool, get_readonly_pool
from app.pii.guard import PIITokenizer


@dataclass
class PatientResolutionResult:
    clarification_message: str | None = None
    options: list[PendingOption] | None = None
    resolved_block: str | None = None
    resolved_ids: list[int] | None = None
    resolved_regs: list[str] | None = None
    resolved_clinic: str | None = None


@dataclass
class _PatientSchemaInfo:
    fq_table: str
    table_name: str
    pk_col: str
    reg_col: str
    name_cols: list[str]
    is_active_col: bool
    clinic_col: str | None = None
    addr_fq: str | None = None
    addr_fk_src: str | None = None
    addr_fk_dst: str | None = None
    addr_col: str | None = None
    addr_has_is_primary: bool = False


_NAME_PART_ORDER = {"first_name": 0, "middle_name": 1, "last_name": 2}
_REG_NAME_FALLBACKS = ("rcc_no", "reg_no", "mrn")


async def _load_patient_schema(conn) -> _PatientSchemaInfo | None:
    root_row = await conn.fetchrow(
        "SELECT table_name, schema_name, is_active_col FROM chatbot.catalog_tables WHERE kind = 'patient_root' LIMIT 1;"
    )
    if not root_row:
        return None
    tname = str(root_row["table_name"])
    sname = str(root_row["schema_name"] or "public")
    fq = tname if "." in tname else f"{sname}.{tname}"

    col_rows = await conn.fetch(
        "SELECT column_name, role, is_pk, is_fk FROM chatbot.catalog_columns WHERE table_name = $1 ORDER BY column_name;",
        tname,
    )
    all_col_names = {str(cr["column_name"]).lower(): str(cr["column_name"]) for cr in col_rows}
    clinic_columns = [str(cr["column_name"]) for cr in col_rows if cr["role"] == "clinic_ref"]
    clinic_col = clinic_columns[0] if len(clinic_columns) == 1 else None
    pk_col = ""
    reg_col = ""
    name_cols: list[str] = []

    for cr in col_rows:
        cname = str(cr["column_name"])
        role = str(cr["role"] or "")
        if cr["is_pk"] and not pk_col:
            pk_col = cname
        elif role == "name_part":
            name_cols.append(cname)

    name_cols.sort(key=lambda c: (_NAME_PART_ORDER.get(c.lower(), 99), c.lower()))

    override_reg = (settings.patient_reg_column or "").strip().lower()
    if override_reg and override_reg in all_col_names:
        reg_col = all_col_names[override_reg]
    else:
        for cr in col_rows:
            cname = str(cr["column_name"])
            if (
                str(cr["role"] or "") == "identifier"
                and not cr["is_pk"]
                and not cr.get("is_fk", False)
                and not cname.lower().endswith("_id")
            ):
                reg_col = cname
                break
        if not reg_col:
            for fb in _REG_NAME_FALLBACKS:
                if fb in all_col_names:
                    reg_col = all_col_names[fb]
                    break

    if not pk_col:
        pk_col = reg_col or "id"
    if not reg_col:
        reg_col = pk_col
    if not name_cols:
        return None

    # Find address table via FK path with an `address` role column (tables/lookups only, never views)
    addr_row = await conn.fetchrow(
        """
        SELECT f.src_table, f.src_column, f.dst_column, t.schema_name, c.column_name AS addr_col,
               EXISTS (
                   SELECT 1 FROM chatbot.catalog_columns cp
                   WHERE cp.table_name = f.src_table AND cp.column_name = 'is_primary'
               ) AS has_is_primary
        FROM chatbot.catalog_fks f
        JOIN chatbot.catalog_tables t ON t.table_name = f.src_table AND t.kind IN ('table', 'lookup')
        JOIN chatbot.catalog_columns c ON c.table_name = f.src_table AND c.role = 'address'
        WHERE f.dst_table = $1 AND NOT c.is_sensitive
        ORDER BY CASE WHEN c.column_name ILIKE '%city%' THEN 0 ELSE 1 END, c.column_name
        LIMIT 1;
        """,
        tname,
    )
    addr_fq = None
    addr_fk_src = None
    addr_fk_dst = None
    addr_col = None
    addr_has_is_primary = False
    if addr_row:
        asrc = str(addr_row["src_table"])
        asch = str(addr_row["schema_name"] or "public")
        addr_fq = asrc if "." in asrc else f"{asch}.{asrc}"
        addr_fk_src = str(addr_row["src_column"])
        addr_fk_dst = str(addr_row["dst_column"])
        addr_col = str(addr_row["addr_col"])
        addr_has_is_primary = bool(addr_row.get("has_is_primary", False))

    return _PatientSchemaInfo(
        fq_table=fq,
        table_name=tname,
        pk_col=pk_col,
        reg_col=reg_col,
        name_cols=name_cols,
        is_active_col=bool(root_row["is_active_col"]),
        clinic_col=clinic_col,
        addr_fq=addr_fq,
        addr_fk_src=addr_fk_src,
        addr_fk_dst=addr_fk_dst,
        addr_col=addr_col,
        addr_has_is_primary=addr_has_is_primary,
    )


# A person named right after one of these words is staff, not a patient. Up to two unmasked
# name words may sit in between, e.g. "doctor Arvind <PERSON_3>" when only the surname was masked.
_STAFF_NAME = re.compile(
    r"\b(?:dr\.?|doctor|physician|consultant|vaidya)\s+"
    r"(?:(?!(?:of|for|to|is|was|the|a|an|assigned|patient|patients)\b)[A-Za-z.']+\s+){0,2}(<PERSON_\d+>)",
    re.IGNORECASE,
)


async def resolve_patients_before_sql(
    pii: PIITokenizer,
    safe_question: str,
    *,
    allowed_clinic_ids: list[int] | None = None,
    staff_context: str = "",
) -> PatientResolutionResult:
    # The user's own wording decides who is staff; a rewritten question may drop "doctor".
    staff = set(_STAFF_NAME.findall(safe_question)) | set(_STAFF_NAME.findall(staff_context))
    targets = [
        (tok, val)
        for tok, val in pii.token_to_val.items()
        if tok in safe_question and (tok.startswith("<PERSON_") or tok.startswith("<REG_ID_"))
        and tok not in staff
    ]
    if not targets:
        return PatientResolutionResult()

    if re.search(r"\bpatients\s+named\b", safe_question, re.IGNORECASE):
        return PatientResolutionResult()

    cat_pool = await get_pool()
    async with cat_pool.acquire() as cat_conn:
        schema = await _load_patient_schema(cat_conn)
    if not schema or (allowed_clinic_ids and not schema.clinic_col):
        return PatientResolutionResult(clarification_message="I could not verify a patient in your authorized clinic records.")

    pool = await get_readonly_pool()
    resolved_items: list[str] = []
    resolved_ids: list[int] = []

    async with pool.acquire() as conn:
        full_name_expr = "CONCAT_WS(' ', " + ", ".join(f"pm.{c}" for c in schema.name_cols) + ")"
        addr_join = ""
        addr_select = "''::text AS extra_loc"
        if not allowed_clinic_ids and schema.addr_fq and schema.addr_fk_src and schema.addr_fk_dst and schema.addr_col:
            order_prim = "ORDER BY is_primary DESC NULLS LAST " if schema.addr_has_is_primary else ""
            addr_join = (
                f"LEFT JOIN LATERAL ("
                f"SELECT {schema.addr_col} FROM {schema.addr_fq} "
                f"WHERE {schema.addr_fk_src} = pm.{schema.addr_fk_dst} {order_prim}LIMIT 1"
                f") pam ON TRUE"
            )
            addr_select = f"COALESCE(pam.{schema.addr_col}, '') AS extra_loc"

        active_filter = "pm.is_active = TRUE AND " if schema.is_active_col else ""
        clinic_args = [allowed_clinic_ids] if allowed_clinic_ids else []

        def clinic_filter(parameter: int) -> str:
            return f"pm.{schema.clinic_col} = ANY(${parameter}::int[]) AND " if clinic_args else ""

        resolved_regs: list[str] = []

        for tok, raw_val in targets:
            val = raw_val.strip()
            if tok.startswith("<REG_ID_"):
                rows = await conn.fetch(
                    f"""
                    SELECT DISTINCT ON (pm.{schema.pk_col}) pm.{schema.pk_col} AS pid, pm.{schema.reg_col} AS reg_val,
                           {full_name_expr} AS full_name, {addr_select}
                    FROM {schema.fq_table} pm
                    {addr_join}
                    WHERE {active_filter}{clinic_filter(2)} pm.{schema.reg_col}::text ILIKE $1
                    ORDER BY pm.{schema.pk_col} LIMIT 9;
                    """,
                    val, *clinic_args,
                )
            else:
                pat = f"%{val}%"
                name_ilike = " OR ".join(f"pm.{c} ILIKE $1" for c in schema.name_cols)
                rows = await conn.fetch(
                    f"""
                    SELECT DISTINCT ON (pm.{schema.pk_col}) pm.{schema.pk_col} AS pid, pm.{schema.reg_col} AS reg_val,
                           {full_name_expr} AS full_name, {addr_select}
                    FROM {schema.fq_table} pm
                    {addr_join}
                    WHERE {active_filter}{clinic_filter(2)} (
                        {full_name_expr} ILIKE $1
                        OR {name_ilike}
                    )
                    ORDER BY pm.{schema.pk_col} LIMIT 9;
                    """,
                    pat, *clinic_args,
                )
                # Token-based fallback when user omits middle name (e.g. "shweta patil" -> "Shweta Manoj Patil")
                if len(rows) == 0:
                    name_tokens = [w for w in re.findall(r"[a-zA-Z]+", val) if len(w) >= 2]
                    if len(name_tokens) >= 2:
                        tok_clauses = []
                        tok_params = []
                        for idx_t, nt in enumerate(name_tokens, start=1):
                            per_col = " OR ".join(f"pm.{c} ILIKE ${idx_t}" for c in schema.name_cols)
                            tok_clauses.append(f"({per_col})")
                            tok_params.append(f"%{nt}%")
                        rows = await conn.fetch(
                            f"""
                            SELECT DISTINCT ON (pm.{schema.pk_col}) pm.{schema.pk_col} AS pid, pm.{schema.reg_col} AS reg_val,
                                   {full_name_expr} AS full_name, {addr_select}
                            FROM {schema.fq_table} pm
                            {addr_join}
                            WHERE {active_filter}{clinic_filter(len(tok_params) + 1)} ({' AND '.join(tok_clauses)})
                            ORDER BY pm.{schema.pk_col} LIMIT 9;
                            """,
                            *tok_params, *clinic_args,
                        )

            if len(rows) == 0:
                # Fuzzy match via pg_trgm on name_part columns, with difflib fallback
                trgm_rows = []
                try:
                    trgm_rows = await conn.fetch(
                        f"""
                        SELECT pm.{schema.pk_col} AS pid, pm.{schema.reg_col} AS reg_val,
                               {full_name_expr} AS full_name,
                               similarity(lower({full_name_expr}), lower($1)) AS sim
                        FROM {schema.fq_table} pm
                        WHERE {active_filter}{clinic_filter(2)} TRUE
                        ORDER BY sim DESC
                        LIMIT 5;
                        """,
                        val, *clinic_args,
                    )
                    trgm_rows = [r for r in trgm_rows if float(r["sim"] or 0.0) >= 0.35][:3]
                except Exception:
                    trgm_rows = []

                if trgm_rows:
                    opts = [
                        PendingOption(
                            label=f"{r['full_name']} ({r['reg_val']})",
                            value=str(r["reg_val"]),
                            meta={"patient_id": int(r["pid"])},
                        )
                        for r in trgm_rows
                    ]
                    opts_str = ", ".join(o.label for o in opts)
                    return PatientResolutionResult(
                        clarification_message=f"No active patient matched that name. Did you mean: {opts_str}?",
                        options=opts,
                    )

                return PatientResolutionResult(
                    clarification_message="No active patient matched that name or registration identifier. Please check the spelling or provide the registration ID.",
                )

            if len(rows) > 1:
                opts = [
                    PendingOption(
                        label=f"{r['reg_val']}: {r['full_name']}" + (f" ({r['extra_loc']})" if r["extra_loc"] else ""),
                        value=str(r["reg_val"]),
                        meta={"patient_id": int(r["pid"])},
                    )
                    for r in rows[:8]
                ]
                opts_str = "\n".join(f"- {o.label}" for o in opts)
                return PatientResolutionResult(
                    clarification_message=f"Multiple active patients match. Which patient do you mean?\n{opts_str}",
                    options=opts,
                )

            r = rows[0]
            resolved_items.append(f"id={r['pid']}")
            resolved_ids.append(int(r["pid"]))
            resolved_regs.append(str(r["reg_val"]))

    if resolved_items:
        resolved_clinic: str | None = None
        if len(resolved_ids) == 1:
            try:
                async with cat_pool.acquire() as cat_conn:
                    c_row = await cat_conn.fetchrow(
                        """
                        SELECT f.src_column, f.dst_table, f.dst_column, t.schema_name
                        FROM chatbot.catalog_fks f
                        JOIN chatbot.catalog_columns cc
                          ON cc.table_name = f.src_table AND cc.column_name = f.src_column AND cc.role = 'clinic_ref'
                        JOIN chatbot.catalog_tables t ON t.table_name = f.dst_table
                        WHERE f.src_table = $1
                        LIMIT 1;
                        """,
                        schema.table_name,
                    )
                if c_row:
                    dst_fq = f"{c_row['schema_name']}.{c_row['dst_table']}"
                    async with pool.acquire() as conn:
                        cl_row = await conn.fetchrow(
                            f"""
                            SELECT cm.*
                            FROM {schema.fq_table} pm
                            JOIN {dst_fq} cm ON cm.{c_row['dst_column']} = pm.{c_row['src_column']}
                            WHERE {clinic_filter(2)} pm.{schema.pk_col} = $1
                            LIMIT 1;
                            """,
                            resolved_ids[0], *clinic_args,
                        )
                        if cl_row:
                            for k in ("short_name", "code", "clinic_code", "name"):
                                if k in cl_row and cl_row[k]:
                                    resolved_clinic = str(cl_row[k]).strip()
                                    break
            except Exception:
                pass
        return PatientResolutionResult(
            resolved_block="RESOLVED PATIENTS: " + ", ".join(resolved_items),
            resolved_ids=resolved_ids,
            resolved_regs=resolved_regs,
            resolved_clinic=resolved_clinic,
        )
    return PatientResolutionResult()
