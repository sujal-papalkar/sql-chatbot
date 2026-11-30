"""
Dynamic PostgreSQL Schema Discovery Engine (On-Demand / Zero RAM Cache).

Fetches table metadata (columns, data types, PKs, FKs, constraints) directly
from PostgreSQL information_schema when needed, avoiding full-schema RAM caching.

Merges live PostgreSQL structural metadata with curated business metadata
(descriptions, allowed values, business rules) for ONLY the requested tables.
"""
import json
import logging
from pathlib import Path
from typing import Any, Optional

import asyncpg

from app.config import settings

logger = logging.getLogger("sql_chatbot.schema_discovery")
_DB_SCHEMAS_SQL = ", ".join(f"'{s.strip()}'" for s in settings.db_schemas.split(",") if s.strip())

TYPE_MAP = {
    "integer": "INTEGER",
    "bigint": "BIGINT",
    "smallint": "SMALLINT",
    "character varying": "STRING",
    "character": "STRING",
    "text": "TEXT",
    "boolean": "BOOLEAN",
    "timestamp without time zone": "TIMESTAMP",
    "timestamp with time zone": "TIMESTAMP",
    "date": "DATE",
    "time without time zone": "TIME",
    "time with time zone": "TIME",
    "numeric": "NUMERIC",
    "double precision": "FLOAT",
    "real": "FLOAT",
    "json": "JSON",
    "jsonb": "JSONB",
    "uuid": "UUID",
    "bytea": "BINARY",
}


def _get_curated_context() -> dict[str, Any]:
    """Reads curated context file containing business descriptions, rules, and enum profiles."""
    path = Path(settings.allowed_tables_file)
    if not path.is_absolute():
        base = Path(__file__).resolve().parent.parent
        if (base / path).exists():
            path = base / path
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception as e:
            logger.warning("Could not read curated schema file %s: %s", path, e)
    return {}


async def _get_db_connection() -> tuple[asyncpg.Connection, bool]:
    """Acquires a pooled connection or creates a temporary one if pool is not yet ready."""
    try:
        from app.db import get_pool
        pool = await get_pool()
        conn = await pool.acquire()
        return conn, True
    except Exception:
        conn = await asyncpg.connect(
            host=settings.db_host,
            port=settings.db_port,
            user=settings.db_user,
            password=settings.db_password,
            database=settings.db_name,
            timeout=float(settings.query_timeout_seconds),
        )
        return conn, False


async def fetch_table_metadata(table_names: list[str]) -> dict[str, Any]:
    """
    On-Demand Schema Fetcher:
    Uses the startup pg_catalog snapshot when available (zero per-request information_schema queries),
    falling back to PostgreSQL information_schema only if snapshot is not yet initialized.
    """
    if not table_names:
        return {}

    from app.snapshot import get_snapshot
    snap = get_snapshot()
    clean_names = list({t.split(".")[-1] for t in table_names if t != "value_catalogs"})
    if snap is not None:
        out: dict[str, Any] = {}
        missing = []
        for t in clean_names:
            info = snap.tables.get(t) or snap.tables.get(t.lower())
            if info:
                tkey = info["table_name"] if info["schema"] == "public" else f"{info['schema']}.{info['table_name']}"
                out[tkey] = info
                out[info["table_name"]] = info
            else:
                missing.append(t)
        if not missing:
            return out

    conn, is_pooled = await _get_db_connection()

    try:
        # 1. Fetch columns for the requested tables
        cols_query = f"""
            SELECT table_schema, table_name, column_name, data_type, is_nullable, ordinal_position
            FROM information_schema.columns
            WHERE table_schema IN ({_DB_SCHEMAS_SQL})
              AND table_name = ANY($1::text[])
            ORDER BY table_schema, table_name, ordinal_position;
        """
        col_rows = await conn.fetch(cols_query, clean_names)

        # 2. Fetch PKs for the requested tables
        pk_query = """
            SELECT tc.table_schema, tc.table_name, kcu.column_name
            FROM information_schema.table_constraints tc
            JOIN information_schema.key_column_usage kcu
              ON tc.constraint_name = kcu.constraint_name
             AND tc.table_schema = kcu.table_schema
            WHERE tc.constraint_type = 'PRIMARY KEY'
              AND tc.table_name = ANY($1::text[]);
        """
        pk_rows = await conn.fetch(pk_query, clean_names)
        pks = {(r["table_schema"], r["table_name"], r["column_name"]) for r in pk_rows}

        # 3. Fetch FKs for the requested tables
        fk_query = """
            SELECT
                tc.table_schema AS src_schema,
                tc.table_name AS src_table,
                kcu.column_name AS src_column,
                ccu.table_schema AS dst_schema,
                ccu.table_name AS dst_table,
                ccu.column_name AS dst_column,
                tc.constraint_name
            FROM information_schema.table_constraints tc
            JOIN information_schema.key_column_usage kcu
              ON tc.constraint_name = kcu.constraint_name
             AND tc.table_schema = kcu.table_schema
            JOIN information_schema.constraint_column_usage ccu
              ON ccu.constraint_name = tc.constraint_name
            WHERE tc.constraint_type = 'FOREIGN KEY'
              AND (tc.table_name = ANY($1::text[]) OR ccu.table_name = ANY($1::text[]));
        """
        fk_rows = await conn.fetch(fk_query, clean_names)
        fks = {(r["src_schema"], r["src_table"], r["src_column"]) for r in fk_rows}

        # 4. Fetch unique constraints
        uniq_query = """
            SELECT tc.table_schema, tc.table_name, kcu.column_name
            FROM information_schema.table_constraints tc
            JOIN information_schema.key_column_usage kcu
              ON tc.constraint_name = kcu.constraint_name
             AND tc.table_schema = kcu.table_schema
            WHERE tc.constraint_type = 'UNIQUE'
              AND tc.table_name = ANY($1::text[]);
        """
        uniq_rows = await conn.fetch(uniq_query, clean_names)
        uniques = {(r["table_schema"], r["table_name"], r["column_name"]) for r in uniq_rows}

        # Group columns by table
        cols_by_table: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for c in col_rows:
            key = (c["table_schema"], c["table_name"])
            col_name = c["column_name"]
            raw_type = (c["data_type"] or "").lower()
            friendly_type = TYPE_MAP.get(raw_type, raw_type.upper() or "TEXT")
            cols_by_table.setdefault(key, []).append({
                "name": col_name,
                "type": friendly_type,
                "nullable": c["is_nullable"] == "YES",
                "pk": (c["table_schema"], c["table_name"], col_name) in pks,
                "fk": (c["table_schema"], c["table_name"], col_name) in fks,
                "unique": (c["table_schema"], c["table_name"], col_name) in uniques,
            })

        # Build relationships for requested tables
        relationships_by_table: dict[str, list[str]] = {}
        for fk in fk_rows:
            src_t = fk["src_table"]
            src_c = fk["src_column"]
            dst_t = fk["dst_table"]
            dst_c = fk["dst_column"]
            rel_str = f"Foreign key `{src_c}` references `{dst_t}`(`{dst_c}`)"
            relationships_by_table.setdefault(src_t, []).append(rel_str)

        curated = _get_curated_context()
        result_schema: dict[str, Any] = {}

        for (s, tbl), cols in cols_by_table.items():
            table_key = tbl if s == "public" else f"{s}.{tbl}"
            curated_info = (
                curated.get(table_key)
                or curated.get(tbl)
                or curated.get(f"{s}.{tbl}")
                or {}
            )

            # Merge column allowed_values / enum profiles
            curated_cols = {c["name"]: c for c in curated_info.get("columns", [])} if isinstance(curated_info, dict) else {}
            for col in cols:
                cname = col["name"]
                if cname in curated_cols:
                    if "allowed_values" in curated_cols[cname]:
                        col["allowed_values"] = curated_cols[cname]["allowed_values"]

            # Merge relationships: DB discovered + curated domain relationships
            merged_rels = list(relationships_by_table.get(tbl, []))
            if isinstance(curated_info, dict) and curated_info.get("relationships"):
                for cr in curated_info["relationships"]:
                    if cr not in merged_rels:
                        merged_rels.append(cr)

            clean_name = tbl.replace("_", " ").title()
            default_desc = f"Stores data for {clean_name} (Schema: {s})."
            desc = curated_info.get("description", default_desc) if isinstance(curated_info, dict) else default_desc

            table_metadata = {
                "schema": s,
                "table_name": tbl,
                "description": desc,
                "columns": cols,
                "relationships": merged_rels,
            }
            if isinstance(curated_info, dict):
                if "business_rules" in curated_info:
                    table_metadata["business_rules"] = curated_info["business_rules"]
                if "example_queries" in curated_info:
                    table_metadata["example_queries"] = curated_info["example_queries"]

            result_schema[table_key] = table_metadata
            result_schema[tbl] = table_metadata

        return result_schema

    finally:
        if is_pooled:
            from app.db import get_pool
            pool = await get_pool()
            await pool.release(conn)
        else:
            await conn.close()


async def validate_tables_against_db(table_names: list[str]) -> list[str]:
    """
    Validates LLM-suggested table names against the curated allowed_tables_file
    and verifies they exist as base tables in PostgreSQL information_schema.
    """
    if not table_names:
        return []

    curated = _get_curated_context()
    curated_bases = {k.split(".")[-1].lower() for k, v in curated.items() if k != "value_catalogs" and isinstance(v, dict)}
    clean_names = list({t.split(".")[-1].strip().lower() for t in table_names if t and t.split(".")[-1].strip().lower() in curated_bases})
    if not clean_names:
        return []

    conn, is_pooled = await _get_db_connection()

    try:
        rows = await conn.fetch(f"""
            SELECT table_name
            FROM information_schema.tables
            WHERE table_schema IN ({_DB_SCHEMAS_SQL})
              AND table_type = 'BASE TABLE'
              AND table_name = ANY($1::text[]);
        """, clean_names)
        valid_set = {r["table_name"].lower() for r in rows}
        return [t for t in clean_names if t in valid_set]
    finally:
        if is_pooled:
            from app.db import get_pool
            pool = await get_pool()
            await pool.release(conn)
        else:
            await conn.close()


async def fetch_columns_for_tables(table_names: list[str]) -> dict[str, set[str]]:
    """
    Returns column sets for ONLY the requested tables.
    Uses startup pg_catalog snapshot when available (zero DB queries).
    """
    if not table_names:
        return {}
    clean_names = list({t.split(".")[-1].lower() for t in table_names if t})
    from app.snapshot import get_snapshot
    snap = get_snapshot()
    if snap is not None:
        cols_map: dict[str, set[str]] = {}
        for t in clean_names:
            if t in snap.columns_by_table:
                cols_map[t] = snap.columns_by_table[t]
                info = snap.tables.get(t)
                if info:
                    cols_map[f"{info['schema']}.{t}"] = snap.columns_by_table[t]
        if cols_map:
            return cols_map
    conn = await asyncpg.connect(
        host=settings.db_host,
        port=settings.db_port,
        user=settings.db_user,
        password=settings.db_password,
        database=settings.db_name,
        timeout=8.0,
    )
    try:
        rows = await conn.fetch(f"""
            SELECT table_schema, table_name, column_name
            FROM information_schema.columns
            WHERE table_schema IN ({_DB_SCHEMAS_SQL})
              AND table_name = ANY($1::text[]);
        """, clean_names)
        cols_map: dict[str, set[str]] = {}
        for r in rows:
            t = r["table_name"].lower()
            s = r["table_schema"].lower()
            c = r["column_name"].lower()
            cols_map.setdefault(t, set()).add(c)
            cols_map.setdefault(f"{s}.{t}", set()).add(c)
        return cols_map
    finally:
        await conn.close()


async def fetch_fks_for_tables(table_names: list[str]) -> dict[tuple[str, str], set[tuple[str, str]]]:
    """
    Returns Foreign Key constraints for ONLY the requested tables.
    Uses startup pg_catalog snapshot when available (zero DB queries).
    """
    if not table_names:
        return {}
    import re
    clean_names = list({t.split(".")[-1].lower() for t in table_names if t})
    from app.snapshot import get_snapshot
    snap = get_snapshot()
    if snap is not None and snap.fks:
        return {k: v for k, v in snap.fks.items() if k[0] in clean_names}
    conn = await asyncpg.connect(
        host=settings.db_host,
        port=settings.db_port,
        user=settings.db_user,
        password=settings.db_password,
        database=settings.db_name,
        timeout=8.0,
    )
    fk_map: dict[tuple[str, str], set[tuple[str, str]]] = {}
    try:
        rows = await conn.fetch(f"""
            SELECT
                tc.table_name AS src_table,
                kcu.column_name AS src_column,
                ccu.table_name AS dst_table,
                ccu.column_name AS dst_column
            FROM information_schema.table_constraints tc
            JOIN information_schema.key_column_usage kcu
              ON tc.constraint_name = kcu.constraint_name
             AND tc.table_schema = kcu.table_schema
            JOIN information_schema.constraint_column_usage ccu
              ON ccu.constraint_name = tc.constraint_name
            WHERE tc.constraint_type = 'FOREIGN KEY'
              AND tc.table_schema IN ({_DB_SCHEMAS_SQL})
              AND tc.table_name = ANY($1::text[]);
        """, clean_names)
        for r in rows:
            src = (r["src_table"].lower(), r["src_column"].lower())
            dst = (r["dst_table"].lower(), r["dst_column"].lower())
            fk_map.setdefault(src, set()).add(dst)
    finally:
        await conn.close()

    # Merge any curated domain relationships (e.g. disease_type_id -> disease_master.id)
    curated = _get_curated_context()
    for tbl in clean_names:
        info = curated.get(tbl)
        if not isinstance(info, dict):
            continue
        for rel in info.get("relationships", []):
            m = re.search(
                r'(?:JOIN|LEFT JOIN)\s+([a-zA-Z0-9_\.]+)(?:\s+([a-zA-Z0-9_]+))?\s+ON\s+([a-zA-Z0-9_\.]+)\.([a-zA-Z0-9_]+)\s*=\s*([a-zA-Z0-9_\.]+)\.([a-zA-Z0-9_]+)',
                rel,
                re.IGNORECASE,
            )
            if m:
                dst_tbl = m.group(1).split(".")[-1].lower()
                alias = (m.group(2) or "").lower()
                t1, c1, t2, c2 = m.group(3).split(".")[-1].lower(), m.group(4).lower(), m.group(5).split(".")[-1].lower(), m.group(6).lower()
                if (t2 == dst_tbl or (alias and t2 == alias)) and t1 == tbl and c1 != "id":
                    fk_map.setdefault((tbl, c1), set()).add((dst_tbl, c2))
                elif (t1 == dst_tbl or (alias and t1 == alias)) and t2 == tbl and c2 != "id":
                    fk_map.setdefault((tbl, c2), set()).add((dst_tbl, c1))

    return fk_map


async def get_all_base_table_names() -> set[str]:
    """Fetches all base table names (and schema-qualified names) from PostgreSQL information_schema."""
    conn = await asyncpg.connect(
        host=settings.db_host,
        port=settings.db_port,
        user=settings.db_user,
        password=settings.db_password,
        database=settings.db_name,
        timeout=8.0,
    )
    try:
        rows = await conn.fetch(f"""
            SELECT table_schema, table_name
            FROM information_schema.tables
            WHERE table_schema IN ({_DB_SCHEMAS_SQL})
              AND table_type = 'BASE TABLE';
        """)
        names = set()
        for r in rows:
            names.add(r["table_name"].lower())
            names.add(f"{r['table_schema'].lower()}.{r['table_name'].lower()}")
        return names
    finally:
        await conn.close()


async def get_broader_table_descriptions(question: str = "", max_candidates: int = 40) -> list[tuple[str, str]]:
    """
    Retrieves a lightweight list of (table_name, description) strictly from the
    curated allowed_tables_file (no full-DB table scan) for LLM fallback routing.
    When `question` is provided, pre-filters to the top `max_candidates` tables
    by word/substring overlap to keep LLM fallback prompts small.
    """
    import re
    curated = _get_curated_context()
    seen: set[str] = set()
    descriptions: list[tuple[str, str]] = []
    for k, info in curated.items():
        if k == "value_catalogs" or not isinstance(info, dict):
            continue
        tbl = k.split(".")[-1]
        if tbl in seen:
            continue
        seen.add(tbl)
        desc = info.get("description", f"Stores clinical records for {tbl.replace('_', ' ').title()}.")
        descriptions.append((tbl, desc))

    descriptions.sort(key=lambda x: x[0])

    if not question or len(descriptions) <= max_candidates:
        return descriptions

    q_words = set(re.findall(r'[a-z0-9]+', question.lower()))
    q_stems = {w.rstrip('s') for w in q_words if len(w) > 2} | q_words

    scored = []
    for tbl, desc in descriptions:
        text_words = set(re.findall(r'[a-z0-9]+', f"{tbl} {desc}".lower()))
        text_stems = {w.rstrip('s') for w in text_words if len(w) > 2} | text_words
        overlap = len(q_stems & text_stems)
        scored.append((overlap, tbl, desc))

    scored.sort(key=lambda x: (-x[0], x[1]))
    return [(tbl, desc) for _, tbl, desc in scored[:max_candidates]]
