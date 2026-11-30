"""
Startup Schema Snapshot, Versioned Drift Detection & Read-Only Clinical Views.

Loads columns, PKs, FKs, array-FKs, enum samples, date columns, is_active flags,
synonyms, and master-term indexes once from PostgreSQL pg_catalog at startup.
Supports atomic background refresh keyed to alembic_version + catalog hash.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from app.cache import invalidate_all_caches
from app.config import settings

logger = logging.getLogger("sql_chatbot.snapshot")

COLUMN_DENYLIST: set[str] = {
    "id_number",
    "photo",
    "password",
    "password_hash",
    "salt",
    "secret",
    "api_key",
    "token",
    "refresh_token",
    "otp",
}

CLINICAL_VIEW_NAMES: tuple[str, ...] = (
    "v_patient_summary",
    "v_diagnosis_all",
    "v_comorbidity_all",
    "v_medication_all",
    "v_visit_all",
    "v_latest_visit",
)


def classify_domain(table_name: str) -> str:
    t = table_name.lower().split(".")[-1]
    if t.startswith("v_"):
        return "views"
    if t.startswith("rac_"):
        return "rac"
    if t.startswith("dwc_baseline_"):
        return "baseline"
    if t.startswith("dwc_visit_"):
        return "visit"
    if t.startswith("patient_"):
        return "patient"
    if t.endswith("_master") or t == "physician_profile":
        return "masters"
    return "admin"


@dataclass
class SchemaSnapshot:
    version: str
    alembic_revision: str
    loaded_at: str
    tables: dict[str, dict[str, Any]] = field(default_factory=dict)
    columns_by_table: dict[str, set[str]] = field(default_factory=dict)
    array_fk_columns: dict[str, set[str]] = field(default_factory=dict)
    date_columns: dict[str, set[str]] = field(default_factory=dict)
    has_is_active: dict[str, bool] = field(default_factory=dict)
    fks: dict[tuple[str, str], set[tuple[str, str]]] = field(default_factory=dict)
    synonyms: dict[str, list[tuple[str, int]]] = field(default_factory=dict)
    master_terms: dict[str, set[str]] = field(default_factory=dict)
    known_names: set[str] = field(default_factory=set)
    domains: dict[str, str] = field(default_factory=dict)
    allowed_names: set[str] = field(default_factory=set)
    # Derived: set of tables that are 1:N children of a parent (inferred from non-unique FK)
    child_one_to_many: set[str] = field(default_factory=set)
    # Derived: map of v_* view name -> tuple of base-table name substrings it covers
    # Populated from pg_depend (view -> base table dependencies) at snapshot build time
    view_covers: dict[str, tuple[str, ...]] = field(default_factory=dict)


_SNAPSHOT: Optional[SchemaSnapshot] = None
_SNAPSHOT_LOCK = asyncio.Lock()


def get_snapshot() -> Optional[SchemaSnapshot]:
    return _SNAPSHOT


def _load_curated_file() -> dict[str, Any]:
    path = Path(settings.allowed_tables_file)
    if not path.is_absolute():
        path = Path(__file__).resolve().parent.parent / path
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def diff_snapshots(old: SchemaSnapshot, new: SchemaSnapshot) -> dict[str, Any]:
    old_tbls = {k.split(".")[-1] for k in old.tables}
    new_tbls = {k.split(".")[-1] for k in new.tables}
    added_tables = sorted(new_tbls - old_tbls)
    dropped_tables = sorted(old_tbls - new_tbls)
    col_changes: dict[str, dict[str, list[str]]] = {}
    for t in sorted(old_tbls & new_tbls):
        oc = old.columns_by_table.get(t, set())
        nc = new.columns_by_table.get(t, set())
        if oc != nc:
            col_changes[t] = {
                "added": sorted(nc - oc),
                "dropped": sorted(oc - nc),
            }
    return {
        "old_version": old.version,
        "new_version": new.version,
        "added_tables": added_tables,
        "dropped_tables": dropped_tables,
        "column_changes": col_changes,
    }


async def build_snapshot() -> SchemaSnapshot:
    from app.db import get_pool

    # Derive configured schemas once so every query below uses settings.db_schemas
    _db_schemas: list[str] = [s.strip() for s in settings.db_schemas.split(",") if s.strip()]
    _schema_tuple_sql = ", ".join(f"'{s}'" for s in _db_schemas)   # e.g. 'public', 'dwc', 'rac'

    curated = _load_curated_file()
    curated_bases = sorted({
        k.split(".")[-1].lower()
        for k, v in curated.items()
        if k != "value_catalogs" and isinstance(v, dict)
    })
    view_names = list(CLINICAL_VIEW_NAMES)
    target_names = sorted(set(curated_bases) | set(view_names))

    pool = await get_pool()
    async with pool.acquire() as conn:

        # 1. Version key from alembic_version (if present) + catalog hash
        alembic_rev = "none"
        try:
            rev = await conn.fetchval("SELECT version_num FROM public.alembic_version LIMIT 1;")
            if rev:
                alembic_rev = str(rev)
        except Exception:
            pass

        # 2. Single pg_catalog query for all columns, types, array flags, PKs
        col_rows = await conn.fetch(f"""
            SELECT
                n.nspname AS table_schema,
                c.relname AS table_name,
                c.relkind AS relkind,
                a.attname AS column_name,
                pg_catalog.format_type(a.atttypid, a.atttypmod) AS formatted_type,
                t.typcategory AS typcategory,
                NOT a.attnotnull AS is_nullable,
                EXISTS (
                    SELECT 1 FROM pg_index i
                    WHERE i.indrelid = c.oid AND i.indisprimary AND a.attnum = ANY(i.indkey)
                ) AS is_pk
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            JOIN pg_attribute a ON a.attrelid = c.oid
            JOIN pg_type t ON t.oid = a.atttypid
            WHERE n.nspname IN ({_schema_tuple_sql})
              AND c.relkind IN ('r', 'v', 'm')
              AND c.relname = ANY($1::text[])
              AND a.attnum > 0
              AND NOT a.attisdropped
            ORDER BY n.nspname, c.relname, a.attnum;
        """, target_names)

        # 3. Single pg_catalog query for all FKs
        fk_rows = await conn.fetch(f"""
            SELECT
                sn.nspname AS src_schema,
                sc.relname AS src_table,
                sa.attname AS src_column,
                tn.nspname AS dst_schema,
                tc.relname AS dst_table,
                ta.attname AS dst_column
            FROM pg_constraint con
            JOIN pg_class sc ON sc.oid = con.conrelid
            JOIN pg_namespace sn ON sn.oid = sc.relnamespace
            JOIN pg_attribute sa ON sa.attrelid = sc.oid AND sa.attnum = ANY(con.conkey)
            JOIN pg_class tc ON tc.oid = con.confrelid
            JOIN pg_namespace tn ON tn.oid = tc.relnamespace
            JOIN pg_attribute ta ON ta.attrelid = tc.oid AND ta.attnum = ANY(con.confkey)
            WHERE con.contype = 'f'
              AND sn.nspname IN ({_schema_tuple_sql})
              AND sc.relname = ANY($1::text[]);
        """, target_names)

        # 4. Load synonyms once
        syn_map: dict[str, list[tuple[str, int]]] = {}
        try:
            syn_rows = await conn.fetch("SELECT keyword, target_table, weight FROM public.chatbot_schema_synonyms;")
            for r in syn_rows:
                kw = str(r["keyword"]).lower().strip()
                syn_map.setdefault(kw, []).append((r["target_table"], int(r["weight"])))
        except Exception as e:
            logger.warning("Synonym snapshot load failed: %s", e)

        # 5. Load master-table terms once into memory — dynamically discovered from all *_master tables
        # that have a 'name' column in the allowed schemas, then map to any clinical table referencing them
        # via FK in snap.fks (built just below). For the first build we do a 2-pass approach:
        # pass 1 → discover all master tables with a 'name' column; pass 2 → FK-driven target routing.
        master_terms: dict[str, set[str]] = {}
        try:
            # Find all *_master tables that have a text/varchar 'name' column
            master_name_rows = await conn.fetch(f"""
                SELECT n.nspname AS schema, c.relname AS tbl
                FROM pg_class c
                JOIN pg_namespace n ON n.oid = c.relnamespace
                JOIN pg_attribute a ON a.attrelid = c.oid
                JOIN pg_type t ON t.oid = a.atttypid
                WHERE n.nspname IN ({_schema_tuple_sql})
                  AND c.relkind IN ('r', 'v')
                  AND c.relname LIKE '%_master'
                  AND a.attname = 'name'
                  AND t.typcategory = 'S'
                  AND a.attnum > 0 AND NOT a.attisdropped;
            """)
            # Also include address city lookup which is structurally equivalent
            master_name_rows_extra = await conn.fetch(f"""
                SELECT n.nspname AS schema, c.relname AS tbl
                FROM pg_class c
                JOIN pg_namespace n ON n.oid = c.relnamespace
                JOIN pg_attribute a ON a.attrelid = c.oid
                WHERE n.nspname IN ({_schema_tuple_sql})
                  AND c.relkind = 'r'
                  AND a.attname = 'city'
                  AND a.attnum > 0 AND NOT a.attisdropped;
            """)

            # Collect all FK references: master_tbl -> set of clinical tables that FK into it
            # We'll build this after fk_rows is processed; for now store (schema, tbl, col) tuples
            master_meta: list[tuple[str, str, str]] = [
                (r["schema"], r["tbl"], "name") for r in master_name_rows
            ] + [
                (r["schema"], r["tbl"], "city") for r in master_name_rows_extra
            ]

            for ms, mt, mc in master_meta:
                try:
                    trows = await conn.fetch(
                        f"SELECT DISTINCT LOWER({mc}::text) AS v FROM {ms}.{mt} WHERE {mc} IS NOT NULL"
                    )
                    # Bucket key = the master table itself (FK mapping done below)
                    bucket = master_terms.setdefault(f"{ms}.{mt}", set())
                    for tr in trows:
                        val = (tr["v"] or "").strip()
                        if len(val) >= 3:
                            bucket.add(val)
                except Exception:
                    pass
        except Exception as e:
            logger.warning("Dynamic master-term discovery failed: %s", e)

        # 6. Sample real distinct values for enum-like columns — dynamically from pg_stats
        # (non-PII text/varchar columns with n_distinct between 2 and enum_max_distinct)
        enum_samples: dict[tuple[str, str], list[str]] = {}
        _enum_max = getattr(settings, "enum_max_distinct", 15)
        _enum_lim = getattr(settings, "enum_sample_limit", 12)
        try:
            pg_stat_rows = await conn.fetch(f"""
                SELECT schemaname AS schema, tablename AS tbl, attname AS col,
                       n_distinct
                FROM pg_stats
                WHERE schemaname IN ({_schema_tuple_sql})
                  AND tablename = ANY($1::text[])
                  AND n_distinct > 0 AND n_distinct <= $2
                  AND attname NOT LIKE '%_id'
                  AND attname NOT LIKE '%_at'
                  AND attname NOT IN (
                    'id_number','photo','password','password_hash','salt',
                    'secret','api_key','token','refresh_token','otp',
                    'created_by','updated_by','deleted_by'
                  );
            """, target_names, float(_enum_max))
            for sr in pg_stat_rows:
                es, et, ec = sr["schema"], sr["tbl"], sr["col"]
                try:
                    erows = await conn.fetch(
                        f"SELECT DISTINCT {ec}::text AS v FROM {es}.{et} WHERE {ec} IS NOT NULL ORDER BY 1 LIMIT {_enum_lim};"
                    )
                    vals = [r["v"] for r in erows if r["v"]]
                    if vals:
                        enum_samples[(et, ec)] = vals
                except Exception:
                    pass
        except Exception as e:
            logger.warning("Dynamic enum sampling failed, skipping: %s", e)

        # 7. Load distinct patient_master name parts for PII Guard tokenization
        known_names: set[str] = set()
        try:
            nrows = await conn.fetch("""
                SELECT first_name, middle_name, last_name
                FROM public.patient_master
                WHERE is_active = TRUE;
            """)
            for nr in nrows:
                for col in ("first_name", "middle_name", "last_name"):
                    val = (nr[col] or "").strip().lower()
                    if len(val) >= 2:
                        known_names.add(val)
        except Exception:
            pass

    # Assemble snapshot structures
    tables: dict[str, dict[str, Any]] = {}
    columns_by_table: dict[str, set[str]] = {}
    array_fk_columns: dict[str, set[str]] = {}
    date_columns: dict[str, set[str]] = {}
    has_is_active: dict[str, bool] = {}
    fks: dict[tuple[str, str], set[tuple[str, str]]] = {}
    domains: dict[str, str] = {}
    allowed_names: set[str] = set()

    fk_by_src_table: dict[str, list[str]] = {}
    fk_col_set: set[tuple[str, str]] = set()
    for r in fk_rows:
        st = r["src_table"].lower()
        sc = r["src_column"].lower()
        dt = r["dst_table"].lower()
        dc = r["dst_column"].lower()
        fks.setdefault((st, sc), set()).add((dt, dc))
        fk_col_set.add((st, sc))
        fk_by_src_table.setdefault(st, []).append(f"Foreign key `{sc}` references `{dt}`(`{dc}`)")

    grouped_cols: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for r in col_rows:
        cname = r["column_name"].lower()
        if cname in COLUMN_DENYLIST:
            continue
        key = (r["table_schema"].lower(), r["table_name"].lower())
        tbl = key[1]
        columns_by_table.setdefault(tbl, set()).add(cname)
        columns_by_table.setdefault(f"{key[0]}.{tbl}", set()).add(cname)

        ftype = (r["formatted_type"] or "").lower()
        tcat = r["typcategory"]
        is_array = tcat == "A" or ftype.endswith("[]")
        if is_array:
            array_fk_columns.setdefault(tbl, set()).add(cname)
        if tcat == "D" or "date" in ftype or "timestamp" in ftype:
            date_columns.setdefault(tbl, set()).add(cname)
        if cname == "is_active":
            has_is_active[tbl] = True

        grouped_cols.setdefault(key, []).append({
            "name": cname,
            "type": ftype.upper(),
            "nullable": bool(r["is_nullable"]),
            "pk": bool(r["is_pk"]),
            "fk": (tbl, cname) in fk_col_set,
            "array": is_array,
        })

    for (s, tbl), cols in grouped_cols.items():
        table_key = tbl if s == "public" else f"{s}.{tbl}"
        curated_info = curated.get(table_key) or curated.get(tbl) or curated.get(f"{s}.{tbl}") or {}
        curated_cols = {c["name"]: c for c in curated_info.get("columns", [])} if isinstance(curated_info, dict) else {}
        for col in cols:
            cinfo = curated_cols.get(col["name"])
            if cinfo and "allowed_values" in cinfo:
                col["allowed_values"] = cinfo["allowed_values"]
            elif (tbl, col["name"]) in enum_samples:
                col["allowed_values"] = enum_samples[(tbl, col["name"])]

        merged_rels = list(fk_by_src_table.get(tbl, []))
        if isinstance(curated_info, dict):
            for cr in curated_info.get("relationships", []):
                if cr not in merged_rels:
                    merged_rels.append(cr)
                m = re.search(
                    r'(?:JOIN|LEFT JOIN)\s+([a-zA-Z0-9_\.]+)(?:\s+([a-zA-Z0-9_]+))?\s+ON\s+([a-zA-Z0-9_\.]+)\.([a-zA-Z0-9_]+)\s*=\s*([a-zA-Z0-9_\.]+)\.([a-zA-Z0-9_]+)',
                    cr,
                    re.IGNORECASE,
                )
                if m:
                    dst_tbl = m.group(1).split(".")[-1].lower()
                    alias = (m.group(2) or "").lower()
                    t1, c1, t2, c2 = m.group(3).split(".")[-1].lower(), m.group(4).lower(), m.group(5).split(".")[-1].lower(), m.group(6).lower()
                    if (t2 == dst_tbl or (alias and t2 == alias)) and t1 == tbl and c1 != "id":
                        fks.setdefault((tbl, c1), set()).add((dst_tbl, c2))
                    elif (t1 == dst_tbl or (alias and t1 == alias)) and t2 == tbl and c2 != "id":
                        fks.setdefault((tbl, c2), set()).add((dst_tbl, c1))

        if tbl.startswith("v_") and "patient_id" in columns_by_table.get(tbl, set()):
            join_hint = f"JOIN public.patient_master pm ON {tbl}.patient_id = pm.id"
            if join_hint not in merged_rels:
                merged_rels.append(join_hint)
        if isinstance(curated_info, dict) and curated_info.get("description"):
            desc = curated_info["description"]
        elif tbl.startswith("v_"):
            topic = tbl[2:].replace("_", " ").replace(" all", "").strip()
            desc = f"Unified active view across all clinics for {topic} with master names pre-joined."
        else:
            desc = f"Stores clinical records for {tbl.replace('_', ' ').title()} (Schema: {s})."
        meta = {
            "schema": s,
            "table_name": tbl,
            "domain": classify_domain(tbl),
            "description": desc,
            "columns": cols,
            "relationships": merged_rels,
        }
        if isinstance(curated_info, dict):
            if "business_rules" in curated_info:
                meta["business_rules"] = curated_info["business_rules"]
            if "example_queries" in curated_info:
                meta["example_queries"] = curated_info["example_queries"]

        tables[table_key] = meta
        tables[tbl] = meta
        domains[tbl] = meta["domain"]
        allowed_names.add(tbl)
        allowed_names.add(f"{s}.{tbl}")

    # Warn if any expected clinical view is missing (must be created via scripts/create_clinical_views.sql)
    for vname in CLINICAL_VIEW_NAMES:
        if vname not in tables:
            logger.warning("Clinical view '%s' is missing in PostgreSQL. Run scripts/create_clinical_views.sql.", vname)

    # --- Derive child_one_to_many: tables that FK into another table on a non-unique FK column ---
    # Strategy: any table T has a FK col C -> parent P, and (T, C) is NOT covered by a unique index
    child_one_to_many: set[str] = set()
    try:
        async with pool.acquire() as _conn2:
            # Get all FK src columns that are NOT part of a unique index (=> 1:N relationship)
            non_unique_fk_rows = await _conn2.fetch(f"""
                SELECT DISTINCT sc.relname AS src_table
                FROM pg_constraint con
                JOIN pg_class sc ON sc.oid = con.conrelid
                JOIN pg_namespace sn ON sn.oid = sc.relnamespace
                WHERE con.contype = 'f'
                  AND sn.nspname IN ({_schema_tuple_sql})
                  AND NOT EXISTS (
                    SELECT 1 FROM pg_index i
                    WHERE i.indrelid = sc.oid
                      AND (i.indisunique OR i.indisprimary)
                      AND con.conkey <@ i.indkey::smallint[]
                  );
            """)
            for r in non_unique_fk_rows:
                child_one_to_many.add(r["src_table"])
    except Exception as e:
        logger.warning("Dynamic 1:N child table detection failed: %s", e)

    # --- Derive view_covers: v_* view -> tuple of base table names it depends on ---
    # This replaces the hardcoded view_covers dict in schema_context.py
    view_covers: dict[str, tuple[str, ...]] = {}
    try:
        async with pool.acquire() as _conn3:
            dep_rows = await _conn3.fetch(f"""
                SELECT DISTINCT
                    v.relname AS view_name,
                    bt.relname AS base_table
                FROM pg_depend d
                JOIN pg_class v ON v.oid = d.refobjid
                JOIN pg_namespace vn ON vn.oid = v.relnamespace
                JOIN pg_class bt ON bt.oid = d.objid
                JOIN pg_namespace bn ON bn.oid = bt.relnamespace
                WHERE d.deptype = 'i'
                  AND v.relkind IN ('v', 'm')
                  AND bt.relkind = 'r'
                  AND vn.nspname IN ({_schema_tuple_sql})
                  AND v.relname LIKE 'v_%';
            """)
            view_base_map: dict[str, list[str]] = {}
            for r in dep_rows:
                view_base_map.setdefault(r["view_name"], []).append(r["base_table"])
            for vname, bases in view_base_map.items():
                view_covers[vname] = tuple(sorted(bases))
    except Exception as e:
        logger.warning("Dynamic view_covers discovery failed: %s", e)

    # --- Resolve master_terms: map keyed by master table -> fk-referring clinical tables ---
    # This replaces hardcoded (target_table, master_query) mapping in term_queries
    resolved_master_terms: dict[str, set[str]] = {}
    for master_key, terms in master_terms.items():
        # master_key is "schema.table" e.g. "public.disease_master" or "public.patient_address_master"
        mbase = master_key.split(".")[-1]
        # Find all clinical tables that have a FK pointing to this master (=> those are the routing targets)
        fk_targets: set[str] = set()
        for (src_t, _), dsts in fks.items():
            for (dst_t, _) in dsts:
                if dst_t == mbase:
                    fk_targets.add(src_t)
        # Also add the master itself as a routing target (for "list all X" queries)
        fk_targets.add(mbase)
        # Distribute terms to each FK target
        for target in fk_targets:
            bucket = resolved_master_terms.setdefault(target, set())
            bucket |= terms
    # Merge the city-based terms as-is (patient_address_master stays its own target)
    for k, v in master_terms.items():
        base = k.split(".")[-1]
        if base not in resolved_master_terms:
            resolved_master_terms[base] = v

    sig_payload = json.dumps(
        {t: sorted(c) for t, c in sorted(columns_by_table.items())},
        sort_keys=True,
    )
    catalog_hash = hashlib.sha256(sig_payload.encode()).hexdigest()[:12]
    version = f"{alembic_rev}:{catalog_hash}"

    return SchemaSnapshot(
        version=version,
        alembic_revision=alembic_rev,
        loaded_at=datetime.now(timezone.utc).isoformat(),
        tables=tables,
        columns_by_table=columns_by_table,
        array_fk_columns=array_fk_columns,
        date_columns=date_columns,
        has_is_active=has_is_active,
        fks=fks,
        synonyms=syn_map,
        master_terms=resolved_master_terms,
        known_names=known_names,
        domains=domains,
        allowed_names=allowed_names,
        child_one_to_many=child_one_to_many,
        view_covers=view_covers,
    )


async def initialize_snapshot() -> SchemaSnapshot:
    global _SNAPSHOT
    async with _SNAPSHOT_LOCK:
        snap = await build_snapshot()
        if _SNAPSHOT is not None and _SNAPSHOT.version != snap.version:
            diff = diff_snapshots(_SNAPSHOT, snap)
            logger.info("Schema snapshot drifted (%s -> %s): %s", _SNAPSHOT.version, snap.version, diff)
            invalidate_all_caches()
        _SNAPSHOT = snap
        logger.info("Schema snapshot loaded: version=%s tables=%d", snap.version, len(snap.domains))
        return snap


async def refresh_snapshot_if_needed() -> SchemaSnapshot:
    snap = await initialize_snapshot()
    return snap
