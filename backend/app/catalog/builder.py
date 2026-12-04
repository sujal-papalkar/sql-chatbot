"""
Offline Catalog Builder (run via scripts/build_catalog.py or POST /api/admin/catalog/rebuild).
Populates chatbot.catalog_* tables from pg_catalog, curated JSON seeds, FK value targets,
and optional OpenAI embeddings.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import uuid
from collections import Counter
from pathlib import Path
from typing import Any

from app.catalog.joins import METADATA_FK_COLUMNS
from app.catalog.models import is_narrative_field
from app.catalog.snapshot import compute_catalog_version
from app.catalog.vocab import build_catalog_vocab
from app.core.config import settings
from app.core.db import get_pool
from app.llm.client import llm_client

logger = logging.getLogger("sql_chatbot.catalog.builder")

COLUMN_DENYLIST = {
    "id_number", "photo", "password", "password_hash",
    "salt", "secret", "token", "refresh_token", "api_key",
}
SECURITY_TABLE_HINTS = {
    "user_master", "role_master", "permission_master", "role_permission_mapping",
    "user_role_mapping", "alembic_version", "audit_job", "transaction_audit",
}


def _schema_list() -> list[str]:
    return [s.strip() for s in settings.db_schemas.split(",") if s.strip()]


def _load_curated_seed() -> dict[str, Any]:
    path = Path(settings.allowed_tables_file)
    if not path.is_absolute():
        base = Path(__file__).resolve().parent.parent.parent
        if (base / path).exists():
            path = base / path
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception as e:
            logger.warning("Could not read curated seed %s: %s", path, e)
    return {}


_AUDIT_COLUMNS = {
    "created_by", "created_on", "created_at", "updated_by", "updated_on",
    "updated_at", "deleted_by", "deleted_on", "deleted_at", "is_active",
}
_PII_ROLES = {"name_part", "contact", "address", "identifier"}


def _classify_domains_for_tables(
    grouped: dict[tuple[str, str], dict[str, Any]],
    fk_rows: list[Any],
    existing_reviewed_domains: dict[str, str],
) -> dict[str, str]:
    """
    Derive catalog_tables.domain from:
    1) Existing human-reviewed domains
    2) Non-public schema names
    3) Statistically common table-name prefixes (>= settings.domain_prefix_min_tables)
    4) FK-connected components
    """
    all_tbls = [tbl for (_, tbl) in grouped]
    prefix_counts: dict[str, int] = {}
    for tbl in all_tbls:
        parts = tbl.lower().split("_")
        if len(parts) >= 2 and len(parts[0]) >= 2:
            prefix_counts[parts[0]] = prefix_counts.get(parts[0], 0) + 1
    common_prefixes = {p for p, cnt in prefix_counts.items() if cnt >= settings.domain_prefix_min_tables}

    # Build undirected FK adjacency (excluding security tables)
    adj: dict[str, set[str]] = {t: set() for t in all_tbls}
    for r in fk_rows:
        s_t = r["src_table"].lower()
        d_t = r["dst_table"].lower()
        if s_t in adj and d_t in adj and s_t != d_t:
            adj[s_t].add(d_t)
            adj[d_t].add(s_t)

    # Connected components
    comp_id: dict[str, int] = {}
    comps: dict[int, list[str]] = {}
    cid = 0
    for t in sorted(all_tbls):
        if t in comp_id:
            continue
        stack = [t]
        comp_id[t] = cid
        comps[cid] = []
        while stack:
            cur = stack.pop()
            comps[cid].append(cur)
            for nb in adj.get(cur, ()):
                if nb not in comp_id:
                    comp_id[nb] = cid
                    stack.append(nb)
        cid += 1

    domains: dict[str, str] = {}
    for (s, tbl) in grouped:
        if tbl in existing_reviewed_domains:
            domains[tbl] = existing_reviewed_domains[tbl]
            continue
        parts = tbl.lower().split("_")
        if len(parts) >= 2 and parts[0] in common_prefixes:
            domains[tbl] = parts[0]
        elif s != "public":
            domains[tbl] = s
        else:
            # Use dominant prefix in FK component if available, else general
            c_members = comps.get(comp_id.get(tbl, -1), [])
            c_prefs = [m.split("_")[0] for m in c_members if "_" in m and m.split("_")[0] in common_prefixes]
            domains[tbl] = c_prefs[0] if c_prefs else "general"
    return domains


def _classify_column_role(
    cname: str,
    dtype: str,
    is_pk: bool,
    is_fk: bool,
    fk_target_table: str | None = None,
    clinic_tables: set[str] | None = None,
    distinct_count: int | None = None,
    total_rows: int | None = None,
) -> str:
    c = cname.lower()
    dt = dtype.lower()
    if c in _AUDIT_COLUMNS:
        return "audit"
    if (
        c == "transfer_from_clinic_id"
        or c.startswith("transfer_from_")
        or "_clinical_" in c
        or c.startswith("clinical_")
    ):
        pass  # Never tag transfer_from_* or clinical_response_* as clinic_ref
    elif c == "clinic_id" or (
        is_fk
        and fk_target_table
        and (fk_target_table.lower() == "clinic_master" or (clinic_tables and fk_target_table.lower() in clinic_tables))
    ):
        return "clinic_ref"
    if is_pk:
        return "identifier"
    if "date" in dt or "time" in dt or c.endswith("_date") or c.endswith("_year") or c.startswith("year_"):
        return "date"
    if any(k in c for k in ("phone", "mobile", "email", "fax", "contact")):
        return "contact"
    if any(k in c for k in ("address", "street", "city", "state", "pincode", "zip", "country", "taluka", "district")):
        return "address"
    if any(k in c for k in ("first_n", "middle_n", "last_n", "surname", "given_n", "full_n")) or (
        "name" in c and any(p in c for p in ("first", "middle", "last", "patient", "person"))
    ):
        return "name_part"
    if is_fk or c.endswith("_id"):
        return "identifier"
    if distinct_count is not None and total_rows and total_rows >= 5 and (distinct_count / total_rows) >= 0.98 and " " not in c:
        return "identifier"
    if any(k in dt for k in ("int", "numeric", "float", "double", "real", "decimal")) and not c.endswith("_no"):
        return "measure"
    if any(k in c for k in ("name", "title", "remark", "comment", "note", "description", "side_effect", "label")):
        return "label"
    if any(k in c for k in ("type", "status", "gender", "sex", "code", "category", "grade", "stage", "system", "blood_group")):
        return "category"
    return "other"


def _singular_token(token: str) -> str:
    if len(token) > 4 and token.endswith("ies"):
        return token[:-3] + "y"
    # "diagnosis", "status" and "class" are singular already.
    if len(token) > 3 and token.endswith("s") and not token.endswith(("ss", "is", "us")):
        return token[:-1]
    return token

_IRREGULAR_FK_OVERRIDES = {
    "complications_id": "comorbidity_complication_master",
    "complications_of_comorbidity_id": "comorbidity_complication_master",
    "complication_id": "comorbidity_complication_master",
    "dosh_drushti_id": "dosha_drushti_master",
    "gradation_id": "disease_grading_master",
    "side_effect_id": "medicine_side_effect_master",
}


def resolve_lookup_table(src_table: str, column: str, table_names: set[str]) -> str | None:
    """Name the lookup a reference column points to, or None when no single table fits.

    A ``*_master`` table qualifies when its name holds every word of the column and its extra
    words come from the source table's own name ("dwc_exam_acanthosis.site_ids" ->
    "acanthosis_site_master"); ``<words>_master`` itself qualifies with no extra words.
    Leading column words that appear in no lookup name ("other" in "other_finding_ids")
    qualify the reference without naming its lookup, so they are ignored. A lookup may also
    end in the schema's naming-convention word, the most common last word of lookup names
    ("certificate_type_master" for "certificate_id"); it ranks below an exact or
    source-qualified name. The caller still verifies stored values before trusting the link.
    """
    col = column.lower()
    stem = col[:-4] if col.endswith("_ids") else col[:-3] if col.endswith("_id") else ""
    lookups = {
        name: name[: -len("_master")].split("_") for name in table_names if name.endswith("_master")
    }
    lookup_words = {word for words in lookups.values() for word in words}
    endings = Counter(words[-1] for words in lookups.values() if len(words) > 1)
    convention = endings.most_common(1)[0][0] if endings else None
    words = [w for w in stem.split("_") if w]
    while words and words[0] not in lookup_words:
        words = words[1:]
    if not words:
        return None
    wanted = set(words)
    context = set(src_table.lower().split("_"))
    # A name qualified by the source table beats the plain name, which beats a convention variant.
    scored: list[tuple[float, str]] = []
    for name, ordered in lookups.items():
        tokens = set(ordered)
        extra = tokens - wanted
        foreign = extra - context
        if wanted <= tokens and (not foreign or (foreign == {convention} and ordered[-1] == convention)):
            scored.append((len(extra - foreign) - 0.5 * len(foreign), name))
    if not scored:
        return None
    scored.sort(reverse=True)
    if len(scored) > 1 and scored[0][0] == scored[1][0]:
        return None
    return scored[0][1]


def _normalize_twin_stem(stem: str) -> str:
    # Clinics differ in plural endings ("visit_comorbidities" / "visit_comorbidity").
    return "_".join(_singular_token(token) for token in stem.lower().split("_"))


def _same_word(a: str, b: str) -> bool:
    """Plural or derived spellings of one word ("medicines"/"medication", "chemo"/"chemotherapy")."""
    a, b = _singular_token(a), _singular_token(b)
    if a == b:
        return True
    shared = len(os.path.commonprefix([a, b]))
    return shared >= 5 and shared >= 0.6 * min(len(a), len(b))


# Twins whose names differ beyond plural endings must also share most of their columns.
_TWIN_MIN_COLUMN_OVERLAP = 0.5


def detect_twin_groups(columns_by_table: dict[str, set[str]]) -> dict[str, str]:
    """Group the clinics' copies of one section ("rac_x" / "dwc_x") under a shared stem.

    Names that match after plural endings always pair. Names that differ by a derived
    spelling pair only when the columns agree and the match is unique on both sides.
    """
    split: dict[str, tuple[str, str]] = {}
    for name in columns_by_table:
        m = re.match(r"^([a-z]{2,5})_(.+)$", name.lower())
        if m:
            split[name] = (m.group(1), _normalize_twin_stem(m.group(2)))
    prefixes_by_stem: dict[str, set[str]] = {}
    for prefix, stem in split.values():
        prefixes_by_stem.setdefault(stem, set()).add(prefix)
    groups = {name: stem for name, (_, stem) in split.items() if len(prefixes_by_stem[stem]) > 1}

    fuzzy: dict[str, list[str]] = {}
    unpaired = [name for name in split if name not in groups]
    for i, a in enumerate(unpaired):
        for b in unpaired[i + 1:]:
            (pa, sa), (pb, sb) = split[a], split[b]
            ta, tb = sa.split("_"), sb.split("_")
            if pa == pb or len(ta) != len(tb) or not all(_same_word(x, y) for x, y in zip(ta, tb)):
                continue
            ca, cb = columns_by_table[a], columns_by_table[b]
            if ca and cb and len(ca & cb) / len(ca | cb) >= _TWIN_MIN_COLUMN_OVERLAP:
                fuzzy.setdefault(a, []).append(b)
                fuzzy.setdefault(b, []).append(a)
    for a, partners in fuzzy.items():
        if len(partners) == 1 and len(fuzzy[partners[0]]) == 1:
            groups[a] = min(split[a][1], split[partners[0]][1])
    return groups


def _parse_view_branches(view_sql: str) -> list[list[str]]:
    """Parses a PostgreSQL view definition into per-UNION-branch referenced table names using sqlglot."""
    import sqlglot
    from sqlglot import exp

    if not view_sql:
        return []
    try:
        parsed = sqlglot.parse_one(view_sql, read="postgres")
    except Exception:
        return []

    ctes = {c.alias_or_name.lower(): c.this for c in parsed.find_all(exp.CTE) if c.alias_or_name}

    def _flatten_union(node: exp.Expression) -> list[exp.Expression]:
        if isinstance(node, exp.Union):
            return _flatten_union(node.left) + _flatten_union(node.right)
        if isinstance(node, exp.Subquery):
            return _flatten_union(node.this)
        return [node]

    def _row_sources(node: exp.Expression, seen: frozenset[str] = frozenset()) -> list[str]:
        """Tables the rows come from: FROM and JOIN sources, through derived tables and CTEs.
        A table read only inside a SELECT-list or WHERE subquery supplies a value, not rows."""
        names: list[str] = []
        for branch in _flatten_union(node):
            if not isinstance(branch, exp.Select):
                continue
            sources = [branch.args.get("from_") or branch.args.get("from"), *(branch.args.get("joins") or [])]
            for source in filter(None, sources):
                names += _source_names(source.this, seen)
        return names

    def _source_names(item: exp.Expression, seen: frozenset[str]) -> list[str]:
        # PostgreSQL prints "FROM ((a JOIN b ON ...) JOIN c ON ...)": parenthesised joins
        # arrive as nested wrappers around a table that carries the joins.
        names: list[str] = []
        while isinstance(item, (exp.Subquery, exp.Paren)) and not isinstance(item.this, (exp.Select, exp.Union)):
            for join in item.args.get("joins") or []:
                names += _source_names(join.this, seen)
            item = item.this
        if isinstance(item, exp.Subquery):
            for join in item.args.get("joins") or []:
                names += _source_names(join.this, seen)
            return _row_sources(item.this, seen) + names
        if isinstance(item, (exp.Select, exp.Union)):
            return _row_sources(item, seen) + names
        if isinstance(item, exp.Table) and item.name:
            name = item.name.lower()
            if name in ctes and name not in seen:
                names = _row_sources(ctes[name], seen | {name}) + names
            elif name not in ctes:
                names.insert(0, name)
            for join in item.args.get("joins") or []:
                names += _source_names(join.this, seen)
        return names

    out: list[list[str]] = []
    for br in _flatten_union(parsed):
        tbls = _row_sources(br)
        if tbls:
            out.append(list(dict.fromkeys(tbls)))
    return out


def _resolve_view_lineage(
    view_defs: dict[str, str],
) -> list[tuple[str, str, int]]:
    """Resolves view -> base_table (recursively through nested views) with branch_idx."""
    raw_branches = {v: _parse_view_branches(sql) for v, sql in view_defs.items()}
    view_names = set(view_defs.keys())
    rows: list[tuple[str, str, int]] = []

    def _expand(tbl: str, seen: set[str]) -> set[str]:
        if tbl not in view_names or tbl in seen:
            return {tbl} if tbl not in view_names else set()
        seen = seen | {tbl}
        res: set[str] = set()
        for br in raw_branches.get(tbl, []):
            for t in br:
                res.update(_expand(t, seen))
        return res

    for vname, branches in raw_branches.items():
        for b_idx, br in enumerate(branches):
            for t in br:
                for base_t in _expand(t, {vname}):
                    rows.append((vname, base_t, b_idx))
    return list(dict.fromkeys(rows))


async def _schema_fingerprint(conn: Any, schemas: list[str]) -> str:
    return await conn.fetchval(
        """
        WITH relations AS (
            SELECT c.oid, c.relkind, n.nspname AS schema_name, c.relname AS relation_name
            FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = ANY($1::text[]) AND c.relkind IN ('r', 'v', 'm')
        ),
        metadata AS (
            SELECT jsonb_build_array(schema_name, relation_name, relkind,
                obj_description(oid, 'pg_class'),
                CASE WHEN relkind IN ('v', 'm') THEN pg_get_viewdef(oid) END) AS item
            FROM relations
            UNION ALL
            SELECT jsonb_build_array(r.schema_name, r.relation_name, a.attname,
                format_type(a.atttypid, a.atttypmod), a.attnotnull, col_description(r.oid, a.attnum))
            FROM relations r JOIN pg_attribute a ON a.attrelid = r.oid
            WHERE a.attnum > 0 AND NOT a.attisdropped
            UNION ALL
            SELECT jsonb_build_array(r.schema_name, r.relation_name, k.conname, pg_get_constraintdef(k.oid))
            FROM relations r JOIN pg_constraint k ON k.conrelid = r.oid
            UNION ALL
            SELECT jsonb_build_array(r.schema_name, r.relation_name, pg_get_indexdef(i.indexrelid))
            FROM relations r JOIN pg_index i ON i.indrelid = r.oid
        )
        SELECT md5(coalesce(string_agg(item::text, chr(10) ORDER BY item::text), ''))
        FROM metadata;
        """,
        schemas,
    )


async def reconcile_catalog_schema() -> bool:
    """Refresh a changed PostgreSQL catalog under a process-independent advisory lock."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        lock_sql = "SELECT pg_try_advisory_lock(hashtext('sql-chatbot-schema-reconcile'));"
        if not await conn.fetchval(lock_sql):
            return False
        try:
            schemas = _schema_list()
            live = await _schema_fingerprint(conn, schemas)
            previous = await conn.fetchval(
                "SELECT value FROM chatbot.catalog_meta WHERE key = 'catalog_schema_fingerprint';"
            )
            if live == previous:
                return False
            result = await build_catalog(
                compute_embeddings=bool((settings.openai_api_key or "").strip()),
                write_proposed_views=False,
            )
            return bool(result["complete"])
        finally:
            await conn.execute("SELECT pg_advisory_unlock(hashtext('sql-chatbot-schema-reconcile'));")


async def reconcile_catalog_schema_periodically(interval: float) -> None:
    while True:
        await asyncio.sleep(interval)
        try:
            await reconcile_catalog_schema()
        except Exception as exc:
            logger.warning("Catalog schema reconciliation failed: %s", type(exc).__name__)


async def build_catalog(
    *,
    compute_embeddings: bool = True,
    use_llm_descriptions: bool = False,
    write_proposed_views: bool = True,
) -> dict[str, Any]:
    schemas = _schema_list()
    curated = _load_curated_seed()
    pool = await get_pool()

    async with pool.acquire() as conn:
        discovered_fingerprint = await _schema_fingerprint(conn, schemas)
        has_vector = bool(
            await conn.fetchval("SELECT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'vector');")
        )
        alembic_rev = "none"
        try:
            rev = await conn.fetchval("SELECT version_num FROM public.alembic_version LIMIT 1;")
            if rev:
                alembic_rev = str(rev)
        except Exception:
            pass

        col_rows = await conn.fetch(
            """
            SELECT
                n.nspname AS table_schema,
                c.relname AS table_name,
                c.relkind AS relkind,
                obj_description(c.oid, 'pg_class') AS table_comment,
                a.attname AS column_name,
                NOT a.attnotnull AS is_nullable,
                col_description(c.oid, a.attnum) AS column_comment,
                pg_catalog.format_type(a.atttypid, a.atttypmod) AS formatted_type,
                t.typcategory AS typcategory,
                EXISTS (
                    SELECT 1 FROM pg_index i
                    WHERE i.indrelid = c.oid AND i.indisprimary AND a.attnum = ANY(i.indkey)
                ) AS is_pk
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            JOIN pg_attribute a ON a.attrelid = c.oid
            JOIN pg_type t ON t.oid = a.atttypid
            WHERE n.nspname = ANY($1::text[])
              AND c.relkind IN ('r', 'v', 'm')
              AND a.attnum > 0
              AND NOT a.attisdropped
            ORDER BY n.nspname, c.relname, a.attnum;
            """,
            schemas,
        )

        # Load view definitions for lineage parsing (B5)
        view_defs_rows = await conn.fetch(
            """
            SELECT c.relname AS view_name, pg_get_viewdef(c.oid, true) AS view_def
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = ANY($1::text[]) AND c.relkind IN ('v', 'm');
            """,
            schemas,
        )
        view_defs = {r["view_name"].lower(): r["view_def"] for r in view_defs_rows if r["view_def"]}
        view_lineage_rows = _resolve_view_lineage(view_defs)

        fk_rows = await conn.fetch(
            """
            SELECT
                sn.nspname AS src_schema,
                sc.relname AS src_table,
                sa.attname AS src_column,
                tn.nspname AS dst_schema,
                tc.relname AS dst_table,
                ta.attname AS dst_column,
                NOT EXISTS (
                    SELECT 1 FROM pg_index i
                    WHERE i.indrelid = sc.oid
                      AND (i.indisunique OR i.indisprimary)
                      AND con.conkey <@ i.indkey::smallint[]
                ) AS is_one_to_many
            FROM pg_constraint con
            JOIN pg_class sc ON sc.oid = con.conrelid
            JOIN pg_namespace sn ON sn.oid = sc.relnamespace
            JOIN pg_attribute sa ON sa.attrelid = sc.oid AND sa.attnum = ANY(con.conkey)
            JOIN pg_class tc ON tc.oid = con.confrelid
            JOIN pg_namespace tn ON tn.oid = tc.relnamespace
            JOIN pg_attribute ta ON ta.attrelid = tc.oid AND ta.attnum = ANY(con.confkey)
            WHERE con.contype = 'f'
              AND sn.nspname = ANY($1::text[]);
            """,
            schemas,
        )

        fk_rows = [dict(r) for r in fk_rows]

        # Group table/column metadata
        grouped: dict[tuple[str, str], dict[str, Any]] = {}
        for r in col_rows:
            s = r["table_schema"].lower()
            tbl = r["table_name"].lower()
            cname = r["column_name"].lower()
            key = (s, tbl)
            if key not in grouped:
                grouped[key] = {
                    "schema": s,
                    "table": tbl,
                    "relkind": r["relkind"].decode() if isinstance(r["relkind"], (bytes, bytearray)) else str(r["relkind"]),
                    "comment": r["table_comment"] or "",
                    "cols": [],
                    "is_active_col": False,
                }
            if cname == "is_active":
                grouped[key]["is_active_col"] = True
            grouped[key]["cols"].append(
                {
                    "name": cname,
                    "comment": r["column_comment"] or "",
                    "is_nullable": bool(r["is_nullable"]),
                    "type": (r["formatted_type"] or "text").upper(),
                    "is_pk": bool(r["is_pk"]),
                    "is_array": r["typcategory"] == "A" or (r["formatted_type"] or "").endswith("[]"),
                    "is_sensitive": cname in COLUMN_DENYLIST,
                }
            )

        all_base_names = {tbl for (_, tbl) in grouped}
        twin_groups = detect_twin_groups({
            tbl: {c["name"] for c in info["cols"]} for (_, tbl), info in grouped.items() if info["relkind"] not in ("v", "m")
        })
        tbl_schema_map = {tbl: s for (s, tbl) in grouped}
        existing_fk_keys = {
            (r["src_table"].lower(), r["src_column"].lower(), r["dst_table"].lower(), r["dst_column"].lower())
            for r in fk_rows
        }

        inferred_fk_keys: set[tuple[str, str]] = set()

        def _add_inferred_fk(src_s: str, src_t: str, src_c: str, dst_t: str, dst_c: str = "id") -> None:
            if dst_t not in all_base_names or src_t == dst_t:
                return
            k = (src_t, src_c, dst_t, dst_c)
            if k in existing_fk_keys:
                return
            existing_fk_keys.add(k)
            inferred_fk_keys.add((src_t, src_c))
            fk_rows.append(
                {
                    "src_schema": src_s,
                    "src_table": src_t,
                    "src_column": src_c,
                    "dst_schema": tbl_schema_map.get(dst_t, "public"),
                    "dst_table": dst_t,
                    "dst_column": dst_c,
                    "is_one_to_many": True,
                }
            )

        # Infer FKs for clinic_id, <stem>_id -> <stem>_master, and irregular overrides
        for (s, tbl), info in grouped.items():
            if info["relkind"] in ("v", "m") or tbl in SECURITY_TABLE_HINTS:
                continue
            for c in info["cols"]:
                cname = c["name"]
                if cname == "clinic_id":
                    _add_inferred_fk(s, tbl, cname, "clinic_master")
                elif cname in _IRREGULAR_FK_OVERRIDES:
                    _add_inferred_fk(s, tbl, cname, _IRREGULAR_FK_OVERRIDES[cname])
                elif (cname.endswith("_id") or c["is_array"] and cname.endswith("_ids")) and cname != "patient_id":
                    target = resolve_lookup_table(tbl, cname, all_base_names)
                    if target:
                        _add_inferred_fk(s, tbl, cname, target)

        fk_src_map = {(r["src_table"].lower(), r["src_column"].lower()): r["dst_table"].lower() for r in fk_rows}
        fk_src_set = set(fk_src_map.keys())
        fk_dst_tables = {r["dst_table"].lower() for r in fk_rows}

        in_degree: dict[str, int] = {}
        for r in fk_rows:
            dt = r["dst_table"].lower()
            in_degree[dt] = in_degree.get(dt, 0) + 1

        # Existing human-reviewed or LLM-enriched table domains & column roles (preserve edits)
        existing_human: dict[str, tuple[str, bool, str, str, str | list[str] | None]] = {}
        try:
            eh_rows = await conn.fetch(
                "SELECT table_name, description, reviewed, domain, description_source, business_rules FROM chatbot.catalog_tables WHERE description_source IN ('human', 'llm') OR reviewed = TRUE;"
            )
            for er in eh_rows:
                existing_human[er["table_name"]] = (
                    er["description"], bool(er["reviewed"]), er["domain"], er["description_source"], er["business_rules"]
                )
        except Exception:
            pass

        existing_reviewed_cols: dict[tuple[str, str], tuple[str, bool]] = {}
        try:
            rc_rows = await conn.fetch(
                "SELECT table_name, column_name, role, value_indexable FROM chatbot.catalog_columns WHERE reviewed = TRUE;"
            )
            for rcr in rc_rows:
                existing_reviewed_cols[(rcr["table_name"], rcr["column_name"])] = (
                    rcr["role"],
                    bool(rcr["value_indexable"]),
                )
        except Exception:
            pass

        existing_reviewed_domains = {t: v[2] for t, v in existing_human.items() if v[1] and v[2]}
        table_domains = _classify_domains_for_tables(grouped, fk_rows, existing_reviewed_domains)

        # Pre-classify column roles for all tables so patient_root & lookup detection use roles
        pre_col_roles: dict[tuple[str, str], str] = {}
        for (s, tbl), info in grouped.items():
            for c in info["cols"]:
                cname = c["name"]
                if (tbl, cname) in existing_reviewed_cols:
                    pre_col_roles[(tbl, cname)] = existing_reviewed_cols[(tbl, cname)][0]
                else:
                    fk_tgt = fk_src_map.get((tbl, cname))
                    pre_col_roles[(tbl, cname)] = _classify_column_role(
                        cname, c["type"], c["is_pk"], (tbl, cname) in fk_src_set, fk_target_table=fk_tgt
                    )

        # Identify patient_root dynamically from roles + inbound FK count (or settings override)
        if settings.patient_root_table.strip():
            patient_root_tbl = settings.patient_root_table.strip().split(".")[-1].lower()
        else:
            pr_candidates: list[tuple[int, str]] = []
            for (_, tbl), info in grouped.items():
                if info["relkind"] in ("v", "m") or tbl in SECURITY_TABLE_HINTS:
                    continue
                roles_in_tbl = {pre_col_roles[(tbl, c["name"])] for c in info["cols"]}
                if "identifier" in roles_in_tbl and "name_part" in roles_in_tbl:
                    pr_candidates.append((in_degree.get(tbl, 0), tbl))
            if not pr_candidates:
                raise RuntimeError(
                    "Unable to determine patient_root table: no table has both 'identifier' and 'name_part' column roles. "
                    "Set PATIENT_ROOT_TABLE in Settings to override."
                )
            pr_candidates.sort(key=lambda x: x[0], reverse=True)
            top_deg = pr_candidates[0][0]
            top_ties = [t for deg, t in pr_candidates if deg == top_deg]
            if len(top_ties) > 1:
                raise RuntimeError(
                    f"Ambiguous patient_root table (tied at inbound FK count {top_deg}): {top_ties}. "
                    "Set PATIENT_ROOT_TABLE in Settings to override."
                )
            patient_root_tbl = pr_candidates[0][1]

        # Infer FKs from any table with `patient_id` -> patient_root.id
        pr_pk_col = "id"
        for (s, tbl), info in grouped.items():
            if tbl == patient_root_tbl:
                for c in info["cols"]:
                    if c["is_pk"]:
                        pr_pk_col = c["name"]
                        break
                break
        for (s, tbl), info in grouped.items():
            if info["relkind"] in ("v", "m") or tbl in SECURITY_TABLE_HINTS or tbl == patient_root_tbl:
                continue
            if any(c["name"] == "patient_id" for c in info["cols"]):
                _add_inferred_fk(s, tbl, "patient_id", patient_root_tbl, pr_pk_col)

        # ARRAY(integer) reference columns have no database constraint. Keep an inferred array
        # relationship only when every stored element exists in the target key column.
        array_columns = {
            (tbl, c["name"]) for (_, tbl), info in grouped.items() if info["relkind"] not in ("v", "m")
            for c in info["cols"] if c["is_array"]
        }

        def _quote(identifier: str) -> str:
            return '"' + identifier.replace('"', '""') + '"'

        verified_fk_rows = []
        for r in fk_rows:
            src_t, src_c = r["src_table"].lower(), r["src_column"].lower()
            is_array_ref = (src_t, src_c) in array_columns
            if not is_array_ref and (src_t, src_c) not in inferred_fk_keys:
                verified_fk_rows.append(r)  # declared by the database
                continue
            # An inferred link is kept only when every stored value exists in the target key.
            values = (
                f"FROM {_quote(r['src_schema'])}.{_quote(src_t)} s "
                f"CROSS JOIN LATERAL unnest(s.{_quote(src_c)}) AS element(value) "
                if is_array_ref else
                f"FROM (SELECT s.{_quote(src_c)} AS value FROM {_quote(r['src_schema'])}.{_quote(src_t)} s) element "
            )
            try:
                has_orphans = await conn.fetchval(
                    f"SELECT EXISTS (SELECT 1 {values}"
                    "WHERE element.value IS NOT NULL AND NOT EXISTS ("
                    f"SELECT 1 FROM {_quote(r['dst_schema'])}.{_quote(r['dst_table'].lower())} d "
                    f"WHERE d.{_quote(r['dst_column'].lower())} = element.value));"
                )
            except Exception as exc:
                logger.warning("Inferred relationship %s.%s -> %s not verified: %s", src_t, src_c, r["dst_table"], type(exc).__name__)
                continue
            if has_orphans:
                logger.warning("Inferred relationship %s.%s -> %s dropped: unmatched values.", src_t, src_c, r["dst_table"])
                continue
            verified_fk_rows.append({**r, "is_one_to_many": True} if is_array_ref else r)
        fk_rows = verified_fk_rows

        fk_src_map = {(r["src_table"].lower(), r["src_column"].lower()): r["dst_table"].lower() for r in fk_rows}
        fk_src_set = set(fk_src_map.keys())
        fk_dst_tables = {r["dst_table"].lower() for r in fk_rows}

        # Existing hashes to skip unchanged embeddings
        existing_hashes: dict[str, str] = {}
        try:
            for hr in await conn.fetch("SELECT table_name, text_hash FROM chatbot.catalog_tables WHERE embedding IS NOT NULL;"):
                existing_hashes[hr["table_name"]] = hr["text_hash"]
        except Exception:
            pass

        table_records: list[dict[str, Any]] = []
        col_records: list[dict[str, Any]] = []
        table_sigs: list[str] = []
        new_snapshot_cols: dict[str, set[str]] = {}
        twin_groups_seen: dict[str, list[str]] = {}

        for (s, tbl), info in sorted(grouped.items()):
            fq = tbl if s == "public" else f"{s}.{tbl}"
            c_info = curated.get(fq) or curated.get(tbl) or curated.get(f"{s}.{tbl}") or {}
            if not isinstance(c_info, dict):
                c_info = {}

            if info["relkind"] in ("v", "m"):
                kind = "view"
            elif tbl in SECURITY_TABLE_HINTS:
                kind = "security"
            elif tbl == patient_root_tbl:
                kind = "patient_root"
            elif c_info.get("kind") in ("lookup", "master") or tbl in fk_dst_tables or tbl.endswith("_lookup") or "mapping" in tbl:
                kind = "lookup"
            else:
                kind = "table"

            twin_grp = twin_groups.get(tbl) if kind == "table" else None
            if twin_grp:
                twin_groups_seen.setdefault(twin_grp, []).append(fq)

            # Description priority: human/llm DB edit > curated JSON > pg_description > auto-generated
            if tbl in existing_human:
                desc, reviewed, _, desc_src, _ = existing_human[tbl]
            elif c_info.get("description"):
                desc = str(c_info["description"])
                desc_src = "human"
                reviewed = True
            elif info["comment"]:
                desc = str(info["comment"])
                desc_src = "human"
                reviewed = True
            elif kind == "view":
                topic = tbl[2:].replace("_", " ").replace(" all", "").strip()
                desc = f"Unified active view across all clinics for {topic} with master names pre-joined."
                desc_src = "auto"
                reviewed = False
            else:
                col_preview = ", ".join(c["name"] for c in info["cols"][:8] if not c["is_sensitive"])
                desc = f"Stores {tbl.replace('_', ' ')} records (schema: {s}). Key columns: {col_preview}."
                desc_src = "auto"
                reviewed = False

            rules = c_info.get("business_rules", []) if isinstance(c_info.get("business_rules"), list) else []
            if tbl in existing_human and existing_human[tbl][1]:
                stored_rules = existing_human[tbl][4]
                if isinstance(stored_rules, str):
                    stored_rules = json.loads(stored_rules)
                if isinstance(stored_rules, list):
                    rules = list(dict.fromkeys([*rules, *(rule for rule in stored_rules if isinstance(rule, str))]))
            col_names = [c["name"] for c in info["cols"]]
            new_snapshot_cols[tbl] = set(col_names)
            table_sigs.append(json.dumps(
                [s, tbl, kind, rules, desc, [(c["name"], c["type"], c["is_nullable"], c["is_pk"], c["comment"]) for c in info["cols"]]],
                ensure_ascii=False,
                sort_keys=True,
            ))

            tbl_domain = table_domains.get(tbl, "general")
            embed_text = f"{tbl} ({tbl_domain}): {desc} Columns: {', '.join(col_names[:25])}"
            text_hash = hashlib.sha256(embed_text.encode("utf-8")).hexdigest()[:16]

            curated_cols = {c["name"]: c for c in c_info.get("columns", []) if isinstance(c, dict) and "name" in c}
            primary_display: list[str] = []
            secondary_display: list[str] = []
            for c in info["cols"]:
                cname = c["name"]
                cc = curated_cols.get(cname, {})
                col_desc = cc.get("description") or c["comment"] or cname.replace("_", " ")
                allowed_vals = cc.get("allowed_values")
                is_fk_col = (tbl, cname) in fk_src_set
                col_role = pre_col_roles.get((tbl, cname), "other")
                col_reviewed = (tbl, cname) in existing_reviewed_cols
                if col_reviewed:
                    val_idx = existing_reviewed_cols[(tbl, cname)][1]
                else:
                    val_idx = (col_role in ("label", "category")) and (not c["is_sensitive"]) and (tbl != patient_root_tbl)
                if is_narrative_field(cname):
                    val_idx = False
                if not c["is_sensitive"]:
                    if col_role in ("label", "category", "date", "measure"):
                        primary_display.append(cname)
                    elif col_role == "other" or (
                        is_fk_col and cname not in METADATA_FK_COLUMNS and cname != "patient_id"
                    ):
                        secondary_display.append(cname)
                c_hash = hashlib.sha256(f"{tbl}.{cname}:{c['type']}:{col_desc}".encode("utf-8")).hexdigest()[:16]
                col_records.append(
                    {
                        "table_name": tbl,
                        "column_name": cname,
                        "data_type": c["type"],
                        "role": col_role,
                        "value_indexable": val_idx,
                        "reviewed": col_reviewed,
                        "is_pk": c["is_pk"],
                        "is_nullable": c["is_nullable"],
                        "is_fk": is_fk_col,
                        "is_array": c["is_array"],
                        "is_sensitive": c["is_sensitive"],
                        "description": col_desc,
                        "allowed_values": allowed_vals,
                        "text_hash": c_hash,
                    }
                )

            table_records.append(
                {
                    "table_name": tbl,
                    "schema_name": s,
                    "domain": tbl_domain,
                    "kind": kind,
                    "description": desc,
                    "description_source": desc_src,
                    "reviewed": reviewed,
                    "business_rules": rules,
                    "display_columns": (primary_display + secondary_display)[: (40 if kind == "view" else 24)],
                    "is_active_col": info["is_active_col"],
                    "twin_group": twin_grp,
                    "text_hash": text_hash,
                    "embed_text": embed_text,
                    "needs_embed": existing_hashes.get(tbl) != text_hash,
                    "row_count": None,
                }
            )

        # Compute exact row_count for every non-security table and view (Fix 1)
        for t in table_records:
            if t["kind"] == "security":
                t["row_count"] = 0
                continue
            try:
                rc = await conn.fetchval(f"SELECT COUNT(*) FROM {t['schema_name']}.{t['table_name']};")
                t["row_count"] = int(rc or 0)
            except Exception as exc:
                logger.debug("Row count failed for %s.%s: %s", t["schema_name"], t["table_name"], exc)
                t["row_count"] = None

        # Enrich auto-generated descriptions with gpt-4o-mini (<=150 words) before embedding
        if compute_embeddings and (settings.openai_api_key or "").strip():
            auto_tables = [t for t in table_records if t["description_source"] == "auto" and t["kind"] != "security"]
            if auto_tables:
                fk_by_tbl: dict[str, list[str]] = {}
                for fr in fk_rows:
                    fk_by_tbl.setdefault(fr["src_table"].lower(), []).append(
                        f"{fr['src_column']}->{fr['dst_table']}.{fr['dst_column']}"
                    )
                sem = asyncio.Semaphore(8)
                client = llm_client._get_client()

                async def _enrich_one(t_rec: dict[str, Any]) -> None:
                    tname = t_rec["table_name"]
                    cols_str = ", ".join(
                        c["column_name"] for c in col_records if c["table_name"] == tname and not c["is_sensitive"]
                    )[:600]
                    fks_str = ", ".join(fk_by_tbl.get(tname, [])[:8]) or "none"
                    prompt_txt = (
                        f"Table: {t_rec['schema_name']}.{tname} (kind={t_rec['kind']}, domain={t_rec['domain']})\n"
                        f"Columns: {cols_str}\n"
                        f"FKs: {fks_str}\n"
                        "Write a concise <=150-word clinical summary covering: (1) clinical purpose, "
                        "(2) cryptic column meanings, (3) doctor phrasing/synonyms, and (4) key FK joins."
                    )
                    async with sem:
                        try:
                            model = settings.intent_model or "gpt-4o-mini"
                            # GPT-6 models reject max_tokens/temperature and count reasoning in the limit.
                            limits = (
                                {"max_completion_tokens": 220 + settings.llm_reasoning_headroom_tokens}
                                if model.startswith("gpt-6") else {"temperature": 0.0, "max_tokens": 220}
                            )
                            resp = await client.chat.completions.create(
                                model=model,
                                **limits,
                                messages=[
                                    {"role": "system", "content": "You summarize clinical PostgreSQL tables concisely for NL2SQL retrieval."},
                                    {"role": "user", "content": prompt_txt},
                                ],
                            )
                            summary = (resp.choices[0].message.content or "").strip()
                            if summary:
                                t_rec["description"] = summary
                                t_rec["description_source"] = "llm"
                                t_rec["embed_text"] = f"{tname} ({t_rec['domain']}): {summary} Columns: {cols_str}"
                                t_rec["text_hash"] = hashlib.sha256(t_rec["embed_text"].encode("utf-8")).hexdigest()[:16]
                                t_rec["needs_embed"] = existing_hashes.get(tname) != t_rec["text_hash"]
                        except Exception as exc:
                            logger.warning("LLM description enrichment skipped for '%s': %s", tname, exc)

                await asyncio.gather(*[_enrich_one(t) for t in auto_tables])

        # Compute embeddings in batches for changed tables only (retry + bisect on failure)
        table_embeddings: dict[str, list[float]] = {}
        failed_embed_ids: list[str] = []
        skipped_embed_count = len(table_records) - len([t for t in table_records if t["needs_embed"]])
        if compute_embeddings:
            to_embed = [t for t in table_records if t["needs_embed"]]

            async def _embed_with_bisect(batch_items: list[dict[str, Any]]) -> None:
                if not batch_items:
                    return
                last_err: Exception | None = None
                for attempt in range(max(1, settings.embed_max_retries)):
                    try:
                        vecs, _ = await llm_client.embed_texts([b["embed_text"] for b in batch_items])
                        for b, v in zip(batch_items, vecs):
                            table_embeddings[b["table_name"]] = v
                        return
                    except Exception as exc:
                        last_err = exc
                        if attempt + 1 < settings.embed_max_retries:
                            await asyncio.sleep(0.5 * (2 ** attempt))

                if len(batch_items) == 1:
                    tid = batch_items[0]["table_name"]
                    logger.error("Embedding failed for table '%s': %s", tid, last_err)
                    failed_embed_ids.append(tid)
                    return

                mid = len(batch_items) // 2
                await _embed_with_bisect(batch_items[:mid])
                await _embed_with_bisect(batch_items[mid:])

            for i in range(0, len(to_embed), 64):
                await _embed_with_bisect(to_embed[i : i + 64])

            summary_msg = (
                f"Embedding summary: embedded={len(table_embeddings)}, "
                f"skipped={skipped_embed_count}, failed={len(failed_embed_ids)} "
                f"(failed_ids={failed_embed_ids})"
            )
            print(summary_msg)
            logger.info(summary_msg)
            if failed_embed_ids:
                fail_ratio = len(failed_embed_ids) / max(1, len(table_records))
                if fail_ratio > 0.05:
                    raise RuntimeError(
                        f"Catalog embedding failed for {len(failed_embed_ids)}/{len(table_records)} "
                        f"tables ({fail_ratio:.1%} > 5%); aborting catalog publish. "
                        f"Failed tables: {failed_embed_ids[:20]}"
                    )
                logger.error(
                    "EMBEDDING DEGRADED: %d/%d tables failed to embed: %s",
                    len(failed_embed_ids),
                    len(table_records),
                    failed_embed_ids,
                )

        # Generate proposed unified views file for twin groups missing a v_* view,
        # and audit existing v_* views for unexposed clinical columns on covered base tables.
        existing_views = {t["table_name"] for t in table_records if t["kind"] == "view"}
        proposed_sql_lines: list[str] = []
        for stem, fq_list in sorted(twin_groups_seen.items()):
            if not any(stem in v for v in existing_views) and len(fq_list) >= 2:
                proposed_sql_lines.append(f"-- Proposed unified view for twin group '{stem}' ({', '.join(fq_list)})")
                proposed_sql_lines.append(f"-- CREATE OR REPLACE VIEW public.v_{stem}_all AS ...")

        cols_by_tbl_map: dict[str, set[str]] = {}
        for c in col_records:
            if not c["is_sensitive"]:
                cols_by_tbl_map.setdefault(c["table_name"], set()).add(c["column_name"].lower())
        skip_audit_cols = _AUDIT_COLUMNS | METADATA_FK_COLUMNS | {"id", "patient_id"}
        view_column_gaps: dict[str, list[str]] = {}
        for vname, base_t, _ in view_lineage_rows:
            vcols = cols_by_tbl_map.get(vname, set())
            bcols = cols_by_tbl_map.get(base_t, set())
            if not vcols or not bcols:
                continue
            for bc in sorted(bcols):
                if bc in skip_audit_cols:
                    continue
                stem = bc[:-3] if bc.endswith("_id") else bc
                if bc in vcols or stem in vcols or any(stem in vc for vc in vcols):
                    continue
                view_column_gaps.setdefault(vname, [])
                entry = f"{base_t}.{bc}"
                if entry not in view_column_gaps[vname]:
                    view_column_gaps[vname].append(entry)
        for vname, gaps in sorted(view_column_gaps.items()):
            proposed_sql_lines.append(f"-- View '{vname}' omits base clinical columns: {', '.join(gaps[:25])}")
        if proposed_sql_lines and write_proposed_views:
            prop_dir = Path(__file__).resolve().parent.parent.parent / "migrations" / "_proposed"
            prop_dir.mkdir(parents=True, exist_ok=True)
            prop_path = prop_dir / "proposed_unified_views.sql"
            prop_path.write_text("\n".join(proposed_sql_lines) + "\n", encoding="utf-8")

        column_embeddings: dict[tuple[str, str], str] = {}
        if compute_embeddings and has_vector and (settings.openai_api_key or "").strip():
            indexed = {
                (r["table_name"], r["column_name"]): r["text_hash"]
                for r in await conn.fetch(
                    "SELECT table_name, column_name, text_hash FROM chatbot.catalog_columns WHERE embedding IS NOT NULL;"
                )
            }
            searchable_tables = {table["table_name"] for table in table_records if table["kind"] != "security"}
            pending_columns = [
                col for col in col_records
                if not col["is_sensitive"] and col["table_name"] in searchable_tables
                and indexed.get((col["table_name"], col["column_name"])) != col["text_hash"]
            ]
            for start in range(0, len(pending_columns), 64):
                batch = pending_columns[start : start + 64]
                try:
                    vectors, _ = await llm_client.embed_texts([
                        f"{col['table_name']}.{col['column_name']} ({col['data_type']}): {col['description']}"
                        for col in batch
                    ])
                    for col, vector in zip(batch, vectors, strict=True):
                        column_embeddings[(col["table_name"], col["column_name"])] = (
                            "[" + ",".join(f"{value:.6f}" for value in vector) + "]"
                        )
                except Exception:
                    logger.warning("Catalog column embedding batch failed at offset %d", start)
                    failed_embed_ids.extend(f"{col['table_name']}.{col['column_name']}" for col in batch)

        relationship_sigs = [json.dumps(dict(fk), sort_keys=True, default=str) for fk in fk_rows]
        view_sigs = [json.dumps([name, sql]) for name, sql in view_defs.items()]
        catalog_version = compute_catalog_version(alembic_rev, table_sigs + relationship_sigs + view_sigs)

        if not table_records:
            raise RuntimeError("Catalog discovery returned no tables. Verify the configured clinical schemas.")

        # Write catalog tables, columns, FKs, values, examples, synonyms in one transaction
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext('sql-chatbot-catalog-values'));")
            await conn.execute(
                "DELETE FROM chatbot.catalog_tables WHERE NOT (table_name = ANY($1::text[]));",
                [table["table_name"] for table in table_records],
            )
            await conn.execute(
                """
                DELETE FROM chatbot.catalog_columns c
                WHERE NOT EXISTS (
                    SELECT 1 FROM unnest($1::text[], $2::text[]) AS live(table_name, column_name)
                    WHERE live.table_name = c.table_name AND live.column_name = c.column_name
                );
                """,
                [col["table_name"] for col in col_records],
                [col["column_name"] for col in col_records],
            )
            for t in table_records:
                emb = table_embeddings.get(t["table_name"])
                emb_param = (
                    ("[" + ",".join(f"{x:.6f}" for x in emb) + "]")
                    if (emb is not None and has_vector)
                    else emb
                )
                tsv_text = f"{t['table_name'].replace('_', ' ')} {t['domain']} {t['description']}"
                if emb is not None:
                    await conn.execute(
                        """
                        INSERT INTO chatbot.catalog_tables (
                            table_name, schema_name, domain, kind, description, description_source,
                            reviewed, business_rules, display_columns, is_active_col, twin_group, text_hash,
                            embedding, tsv, row_count, row_count_updated_at, updated_at
                        ) VALUES (
                            $1, $2, $3, $4, $5, $6,
                            $7, $8::jsonb, $9, $10, $11, $12,
                            $13, to_tsvector('english', $14), $15, now(), now()
                        )
                        ON CONFLICT (table_name) DO UPDATE SET
                            schema_name = EXCLUDED.schema_name,
                            domain = EXCLUDED.domain,
                            kind = EXCLUDED.kind,
                            description = EXCLUDED.description,
                            description_source = EXCLUDED.description_source,
                            reviewed = EXCLUDED.reviewed,
                            business_rules = EXCLUDED.business_rules,
                            display_columns = EXCLUDED.display_columns,
                            is_active_col = EXCLUDED.is_active_col,
                            twin_group = EXCLUDED.twin_group,
                            text_hash = EXCLUDED.text_hash,
                            embedding = EXCLUDED.embedding,
                            tsv = EXCLUDED.tsv,
                            row_count = EXCLUDED.row_count,
                            row_count_updated_at = now(),
                            updated_at = now();
                        """,
                        t["table_name"], t["schema_name"], t["domain"], t["kind"],
                        t["description"], t["description_source"], t["reviewed"],
                        json.dumps(t["business_rules"]), t["display_columns"], t["is_active_col"], t["twin_group"],
                        t["text_hash"], emb_param, tsv_text, t["row_count"],
                    )
                else:
                    await conn.execute(
                        """
                        INSERT INTO chatbot.catalog_tables (
                            table_name, schema_name, domain, kind, description, description_source,
                            reviewed, business_rules, display_columns, is_active_col, twin_group, text_hash,
                            tsv, row_count, row_count_updated_at, updated_at
                        ) VALUES (
                            $1, $2, $3, $4, $5, $6,
                            $7, $8::jsonb, $9, $10, $11, $12,
                            to_tsvector('english', $13), $14, now(), now()
                        )
                        ON CONFLICT (table_name) DO UPDATE SET
                            schema_name = EXCLUDED.schema_name,
                            domain = EXCLUDED.domain,
                            kind = EXCLUDED.kind,
                            description = EXCLUDED.description,
                            description_source = EXCLUDED.description_source,
                            reviewed = EXCLUDED.reviewed,
                            business_rules = EXCLUDED.business_rules,
                            display_columns = EXCLUDED.display_columns,
                            is_active_col = EXCLUDED.is_active_col,
                            twin_group = EXCLUDED.twin_group,
                            embedding = CASE
                                WHEN catalog_tables.text_hash IS DISTINCT FROM EXCLUDED.text_hash
                                THEN NULL ELSE catalog_tables.embedding END,
                            text_hash = EXCLUDED.text_hash,
                            tsv = EXCLUDED.tsv,
                            row_count = EXCLUDED.row_count,
                            row_count_updated_at = now(),
                            updated_at = now();
                        """,
                        t["table_name"], t["schema_name"], t["domain"], t["kind"],
                        t["description"], t["description_source"], t["reviewed"],
                        json.dumps(t["business_rules"]), t["display_columns"], t["is_active_col"], t["twin_group"],
                        t["text_hash"], tsv_text, t["row_count"],
                    )

            for c in col_records:
                await conn.execute(
                    """
                    INSERT INTO chatbot.catalog_columns (
                        table_name, column_name, data_type, role, value_indexable, reviewed,
                        is_pk, is_fk, is_array, is_sensitive, description, allowed_values, text_hash, is_nullable
                    ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12::jsonb, $13, $14)
                    ON CONFLICT (table_name, column_name) DO UPDATE SET
                        data_type = EXCLUDED.data_type,
                        role = CASE WHEN chatbot.catalog_columns.reviewed THEN chatbot.catalog_columns.role ELSE EXCLUDED.role END,
                        value_indexable = CASE WHEN chatbot.catalog_columns.reviewed THEN chatbot.catalog_columns.value_indexable ELSE EXCLUDED.value_indexable END,
                        is_pk = EXCLUDED.is_pk,
                        is_fk = EXCLUDED.is_fk,
                        is_array = EXCLUDED.is_array,
                        is_sensitive = EXCLUDED.is_sensitive,
                        description = EXCLUDED.description,
                        allowed_values = EXCLUDED.allowed_values,
                        embedding = CASE
                            WHEN catalog_columns.text_hash IS DISTINCT FROM EXCLUDED.text_hash OR EXCLUDED.is_sensitive
                            THEN NULL ELSE catalog_columns.embedding END,
                        text_hash = EXCLUDED.text_hash,
                        is_nullable = EXCLUDED.is_nullable
                    WHERE (catalog_columns.data_type, catalog_columns.is_pk, catalog_columns.is_fk,
                           catalog_columns.is_array, catalog_columns.is_sensitive, catalog_columns.description,
                           catalog_columns.allowed_values, catalog_columns.text_hash, catalog_columns.is_nullable)
                      IS DISTINCT FROM
                          (EXCLUDED.data_type, EXCLUDED.is_pk, EXCLUDED.is_fk, EXCLUDED.is_array,
                           EXCLUDED.is_sensitive, EXCLUDED.description, EXCLUDED.allowed_values,
                           EXCLUDED.text_hash, EXCLUDED.is_nullable)
                       OR (NOT catalog_columns.reviewed AND
                           (catalog_columns.role, catalog_columns.value_indexable)
                           IS DISTINCT FROM (EXCLUDED.role, EXCLUDED.value_indexable));
                    """,
                    c["table_name"], c["column_name"], c["data_type"], c["role"],
                    c["value_indexable"], c["reviewed"],
                    c["is_pk"], c["is_fk"], c["is_array"], c["is_sensitive"],
                    c["description"],
                    json.dumps(c["allowed_values"]) if c["allowed_values"] is not None else None,
                    c["text_hash"], c["is_nullable"],
                )

            if column_embeddings:
                await conn.executemany(
                    "UPDATE chatbot.catalog_columns SET embedding = $3 WHERE table_name = $1 AND column_name = $2;",
                    [(table, column, vector) for (table, column), vector in column_embeddings.items()],
                    timeout=120.0,
                )

            await conn.execute("DELETE FROM chatbot.catalog_fks;")
            for r in fk_rows:
                await conn.execute(
                    """
                    INSERT INTO chatbot.catalog_fks (src_table, src_column, dst_table, dst_column, is_one_to_many)
                    VALUES ($1, $2, $3, $4, $5)
                    ON CONFLICT DO NOTHING;
                    """,
                    r["src_table"].lower(), r["src_column"].lower(),
                    r["dst_table"].lower(), r["dst_column"].lower(),
                    bool(r["is_one_to_many"]),
                )
            # Connect views with a patient FK column to patient_root so FK graph joins views to patient_root
            pr_fk_cols = {r["src_column"].lower(): r["dst_column"].lower() for r in fk_rows if r["dst_table"].lower() == patient_root_tbl}
            for t in table_records:
                if t["kind"] == "view":
                    v_cols = {c["column_name"] for c in col_records if c["table_name"] == t["table_name"]}
                    for fk_col, dst_col in pr_fk_cols.items():
                        if fk_col in v_cols:
                            await conn.execute(
                                """
                                INSERT INTO chatbot.catalog_fks (src_table, src_column, dst_table, dst_column, is_one_to_many)
                                VALUES ($1, $2, $3, $4, TRUE)
                                ON CONFLICT DO NOTHING;
                                """,
                                t["table_name"],
                                fk_col,
                                patient_root_tbl,
                                dst_col,
                            )

            # Seed examples from curated JSON
            for k, info in curated.items():
                if not isinstance(info, dict):
                    continue
                tbl_name = k.split(".")[-1].lower()
                for ex in info.get("example_queries", []):
                    q = ex.get("question") or ex.get("q") or ""
                    sql = ex.get("sql") or ""
                    if not q or not sql:
                        continue
                    ex_hash = hashlib.sha256(f"{q}::{sql}".encode("utf-8")).hexdigest()[:16]
                    exists = await conn.fetchval(
                        "SELECT 1 FROM chatbot.catalog_examples WHERE text_hash = $1;", ex_hash
                    )
                    if not exists:
                        await conn.execute(
                            """
                            INSERT INTO chatbot.catalog_examples (id, question, sql, tables, verified, source, text_hash)
                            VALUES ($1, $2, $3, $4, TRUE, 'seed', $5);
                            """,
                            uuid.uuid4(), q, sql, [tbl_name], ex_hash,
                        )

            # Compute text-embedding-3-small embeddings for verified catalog_examples missing embeddings
            if compute_embeddings and (settings.openai_api_key or "").strip():
                ex_missing = await conn.fetch(
                    """
                    SELECT id, question FROM chatbot.catalog_examples
                    WHERE verified AND embedding IS NULL
                      AND (source NOT LIKE 'feedback_verified%' OR source = 'feedback_verified:' || $1);
                    """,
                    catalog_version,
                )
                for i in range(0, len(ex_missing), 64):
                    batch = ex_missing[i : i + 64]
                    try:
                        vecs, _ = await llm_client.embed_texts([str(r["question"]) for r in batch])
                        for r, v in zip(batch, vecs):
                            emb_val = ("[" + ",".join(f"{x:.6f}" for x in v) + "]") if has_vector else v
                            await conn.execute(
                                "UPDATE chatbot.catalog_examples SET embedding = $1 WHERE id = $2;",
                                emb_val,
                                r["id"],
                            )
                    except Exception as exc:
                        logger.warning("Example embedding batch failed: %s", exc)

            # Build catalog_values from lookup tables and value_indexable label/category columns
            await _rebuild_catalog_values(conn, grouped, table_records, col_records, fk_rows)
            if compute_embeddings and (settings.openai_api_key or "").strip():
                await _embed_missing_catalog_values(conn, has_vector)
            await _rebuild_catalog_scopes(conn, grouped, table_records, col_records, fk_rows)

            # Migrate synonyms from public.chatbot_schema_synonyms if present
            try:
                async with conn.transaction():
                    syn_rows = await conn.fetch("SELECT keyword, target_table, weight FROM public.chatbot_schema_synonyms;")
                    for sr in syn_rows:
                        await conn.execute(
                            """
                            INSERT INTO chatbot.catalog_synonyms (keyword, target_table, weight, source)
                            VALUES ($1, $2, $3, 'seed')
                            ON CONFLICT (keyword, target_table) DO UPDATE SET weight = EXCLUDED.weight;
                            """,
                            str(sr["keyword"]).lower().strip(),
                            str(sr["target_table"]).lower().strip(),
                            int(sr["weight"]),
                        )
            except Exception:
                pass

            await conn.execute("DELETE FROM chatbot.catalog_view_sources;")
            for vname, base_t, b_idx in view_lineage_rows:
                await conn.execute(
                    """
                    INSERT INTO chatbot.catalog_view_sources (view_name, base_table, branch_idx)
                    VALUES ($1, $2, $3) ON CONFLICT DO NOTHING;
                    """,
                    vname,
                    base_t,
                    b_idx,
                )

            if discovered_fingerprint != await _schema_fingerprint(conn, schemas):
                raise RuntimeError("PostgreSQL schema changed during discovery. Catalog changes were rolled back.")

            if not failed_embed_ids:
                await conn.execute(
                    """
                    INSERT INTO chatbot.catalog_meta (key, value, updated_at)
                    VALUES ('catalog_version', $1, now())
                    ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now();
                    """,
                    catalog_version,
                )
                await conn.execute(
                    """
                    INSERT INTO chatbot.catalog_meta (key, value, updated_at)
                    VALUES ('catalog_schema_fingerprint', $1, now())
                    ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now();
                    """,
                    discovered_fingerprint,
                )
            else:
                logger.warning("Catalog version NOT marked complete due to %d failed embeddings.", len(failed_embed_ids))
            missing_embed_count = int(
                await conn.fetchval(
                    "SELECT COUNT(*) FROM chatbot.catalog_tables WHERE embedding IS NULL AND kind <> 'security';"
                )
                or 0
            )
            await conn.execute(
                """
                INSERT INTO chatbot.catalog_meta (key, value, updated_at)
                VALUES ('tables_without_embeddings', $1, now())
                ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now();
                """,
                str(missing_embed_count),
            )
            await build_catalog_vocab(conn)

    return {
        "catalog_version": catalog_version if not failed_embed_ids else None,
        "complete": not failed_embed_ids,
        "tables_indexed": len(table_records),
        "columns_indexed": len(col_records),
        "fks_indexed": len(fk_rows),
        "embeddings_computed": len(table_embeddings),
        "column_embeddings_computed": len(column_embeddings),
        "embeddings_skipped": skipped_embed_count,
        "failed_embeddings": failed_embed_ids,
        "has_pgvector": has_vector,
        "view_column_gaps": {k: len(v) for k, v in view_column_gaps.items()},
    }


async def _rebuild_catalog_values(
    conn: Any,
    grouped: dict[tuple[str, str], dict[str, Any]],
    table_records: list[dict[str, Any]],
    col_records: list[dict[str, Any]],
    fk_rows: list[Any],
) -> None:
    """Index distinct lookup values from FK-targeted/lookup tables and value_indexable label/category columns."""
    tbl_meta = {t["table_name"]: t for t in table_records}
    schema_by_tbl = {tbl: s for (s, tbl) in grouped}
    fk_targets = {r["dst_table"].lower() for r in fk_rows}
    max_distinct = settings.value_index_max_distinct

    for c in col_records:
        tbl = c["table_name"]
        cname = c["column_name"]
        tinfo = tbl_meta.get(tbl)
        if not tinfo or tinfo["kind"] in ("security", "patient_root"):
            continue
        if c["role"] not in ("label", "category") or not c["value_indexable"] or c["is_sensitive"] or is_narrative_field(cname):
            continue
        # Index columns on lookup/FK-target tables, unified views (Fix 3), or reviewed columns
        is_lookup_or_view = tinfo["kind"] in ("lookup", "view") or tbl in fk_targets
        if not is_lookup_or_view and not c.get("reviewed"):
            continue
        schema = schema_by_tbl.get(tbl, tinfo["schema_name"])
        try:
            source = ".".join('"' + identifier.replace('"', '""') + '"' for identifier in (schema, tbl))
            field = '"' + cname.replace('"', '""') + '"'
            active_only = " AND is_active IS TRUE" if tinfo.get("is_active_col") else ""
            async with conn.transaction():
                rows = await conn.fetch(
                    f"SELECT DISTINCT {field} AS val FROM {source} "
                    f"WHERE {field} IS NOT NULL{active_only} ORDER BY 1 LIMIT $1;",
                    max_distinct + 1,
                )
                vals_list = [] if len(rows) > max_distinct else sorted({
                    str(row["val"]).strip() for row in rows if len(str(row["val"]).strip()) >= 2
                })
                entity_type = tbl if tinfo["kind"] == "view" else tbl.removesuffix("_lookup")
                await conn.execute(
                    """
                    DELETE FROM chatbot.catalog_values
                    WHERE entity_type = $1 AND target_table = $2 AND target_column = $3
                      AND NOT (normalized_value = ANY($4::text[]));
                    """,
                    entity_type, tbl, cname, [val.lower() for val in vals_list],
                )
                await conn.executemany(
                    """
                    INSERT INTO chatbot.catalog_values (entity_type, value, normalized_value, target_table, target_column)
                    VALUES ($1, $2, $3, $4, $5)
                    ON CONFLICT DO NOTHING;
                    """,
                    [(entity_type, val, val.lower(), tbl, cname) for val in vals_list],
                )
                if tinfo["kind"] == "view":
                    await conn.execute(
                        """
                        UPDATE chatbot.catalog_columns
                        SET allowed_values = $1::jsonb
                        WHERE table_name = $2 AND column_name = $3 AND NOT reviewed;
                        """,
                        json.dumps(vals_list) if vals_list else None, tbl, cname,
                    )
        except Exception as exc:
            logger.debug("Skipping value indexing for %s.%s: %s", tbl, cname, exc)


async def _embed_missing_catalog_values(conn: Any, has_vector: bool = True) -> int:
    """Compute embeddings for distinct catalog_values rows missing an embedding."""
    if not (settings.openai_api_key or "").strip():
        return 0
    rows = await conn.fetch(
        "SELECT DISTINCT value FROM chatbot.catalog_values WHERE embedding IS NULL AND length(trim(value)) > 0;"
    )
    values = [str(r["value"]) for r in rows]
    if not values:
        return 0
    updated = 0
    batch_size = max(64, int(getattr(settings, "embed_batch_size", 256) or 256))
    for i in range(0, len(values), batch_size):
        batch = values[i : i + batch_size]
        try:
            vecs, _ = await llm_client.embed_texts(batch)
            for val, v in zip(batch, vecs):
                emb_val = ("[" + ",".join(f"{x:.6f}" for x in v) + "]") if has_vector else v
                await conn.execute(
                    "UPDATE chatbot.catalog_values SET embedding = $1 WHERE value = $2 AND embedding IS NULL;",
                    emb_val,
                    val,
                )
                updated += 1
        except Exception as exc:
            logger.warning("Catalog value embedding batch failed: %s", exc)
    return updated


async def refresh_catalog_values(*, minimum_interval: float = 0) -> bool:
    """Refresh indexed lookup values, coordinating concurrent server workers through PostgreSQL."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            locked = await conn.fetchval(
                "SELECT pg_try_advisory_xact_lock(hashtext('sql-chatbot-catalog-values'));"
            )
            if not locked:
                return False
            if minimum_interval and await conn.fetchval(
                """
                SELECT EXISTS (
                    SELECT 1 FROM chatbot.catalog_meta
                    WHERE key = 'catalog_values_refreshed'
                      AND updated_at > now() - $1::double precision * interval '1 second'
                );
                """,
                minimum_interval,
            ):
                return False
            tables = [dict(row) for row in await conn.fetch(
                """SELECT table_name, schema_name, kind, is_active_col
                FROM chatbot.catalog_tables
                WHERE $1::double precision = 0 OR kind IN ('master', 'lookup');""",
                minimum_interval,
            )]
            columns = [dict(row) for row in await conn.fetch(
                """SELECT table_name, column_name, role, value_indexable, reviewed, is_sensitive
                FROM chatbot.catalog_columns WHERE value_indexable AND NOT is_sensitive;"""
            )]
            foreign_keys = await conn.fetch("SELECT DISTINCT dst_table FROM chatbot.catalog_fks;")
            await _rebuild_catalog_values(conn, {}, tables, columns, foreign_keys)
            await conn.execute(
                """
                DELETE FROM chatbot.validated_sql_templates
                WHERE context_key IN (
                    SELECT context_key FROM chatbot.validated_sql_templates
                    WHERE expires_at <= now() ORDER BY expires_at LIMIT 1000
                );
                """
            )
            await conn.execute(
                """
                INSERT INTO chatbot.catalog_meta (key, value, updated_at)
                VALUES ('catalog_values_refreshed', '', now())
                ON CONFLICT (key) DO UPDATE SET updated_at = EXCLUDED.updated_at;
                """
            )
            return True


async def refresh_catalog_values_periodically(interval: float) -> None:
    while True:
        await asyncio.sleep(interval)
        try:
            await refresh_catalog_values(minimum_interval=interval)
        except Exception as exc:
            logger.warning("Periodic catalog value refresh failed: %s", type(exc).__name__)


async def _rebuild_catalog_scopes(
    conn: Any,
    grouped: dict[tuple[str, str], dict[str, Any]],
    table_records: list[dict[str, Any]],
    col_records: list[dict[str, Any]],
    fk_rows: list[Any],
) -> None:
    """Populate chatbot.catalog_scopes from stored domains, non-public schemas, and clinic lookup values."""
    await conn.execute("DELETE FROM chatbot.catalog_scopes;")
    seen: set[str] = set()

    async def _add_scope(val: str, stype: str, src: str) -> None:
        v = (val or "").strip().lower()
        if len(v) < 2 or v in seen:
            return
        seen.add(v)
        await conn.execute(
            """
            INSERT INTO chatbot.catalog_scopes (scope_value, scope_type, source_table)
            VALUES ($1, $2, $3)
            ON CONFLICT (scope_value) DO UPDATE SET scope_type = EXCLUDED.scope_type, source_table = EXCLUDED.source_table, updated_at = now();
            """,
            v, stype, src,
        )

    for t in table_records:
        if t["kind"] == "security":
            continue
        if t["schema_name"] != "public":
            await _add_scope(t["schema_name"], "schema", t["table_name"])

    for t in table_records:
        if t["kind"] == "security":
            continue
        if t["domain"] and t["domain"] != "general":
            await _add_scope(t["domain"], "domain", t["table_name"])

    # Clinic names from lookup tables targeted by clinic_ref columns
    clinic_ref_cols = {(c["table_name"], c["column_name"]) for c in col_records if c["role"] == "clinic_ref"}
    clinic_tables: set[str] = set()
    for fk in fk_rows:
        if (fk["src_table"].lower(), fk["src_column"].lower()) in clinic_ref_cols:
            clinic_tables.add(fk["dst_table"].lower())

    schema_by_tbl = {tbl: s for (s, tbl) in grouped}
    for ctbl in clinic_tables:
        label_cols = [c["column_name"] for c in col_records if c["table_name"] == ctbl and c["role"] in ("label", "category") and not c["is_sensitive"]]
        if not label_cols:
            continue
        schema = schema_by_tbl.get(ctbl, "public")
        try:
            rows = await conn.fetch(f"SELECT DISTINCT {label_cols[0]} AS val FROM {schema}.{ctbl} WHERE {label_cols[0]} IS NOT NULL LIMIT 100;")
            for r in rows:
                await _add_scope(str(r["val"]), "clinic", ctbl)
        except Exception:
            pass
