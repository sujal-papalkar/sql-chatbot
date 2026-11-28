"""
Schema Context & Database-Driven Dynamic Routing Engine.

No full-schema RAM caching: Fetches table metadata (columns, types, PKs, FKs) on-demand from PostgreSQL.
No value-catalog RAM caching: Queries original master tables dynamically for medicines, diseases, and cities.
Database-driven synonyms: Retrieves keyword-to-table mappings from PostgreSQL (chatbot_schema_synonyms).
LLM Fallback: Suggests schema when keyword confidence is low, strictly validated against PostgreSQL metadata.
Multi-hop JOINs: Graph-based relationship resolution along verified foreign keys.
"""
import asyncio
import difflib
import json
import logging
import re
from pathlib import Path
from typing import Any, Optional

import asyncpg

from app.config import settings
from app.schema_discovery import (
    fetch_table_metadata,
    validate_tables_against_db,
    get_broader_table_descriptions,
    get_all_base_table_names,
    _get_curated_context,
)
from app.join_resolver import resolve_joins

logger = logging.getLogger("sql_chatbot.schema")


async def _get_db_connection() -> tuple[asyncpg.Connection, bool]:
    """Helper to acquire an asyncpg connection from pool or connect directly."""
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
            timeout=8.0,
        )
        return conn, False


def load_schema() -> dict[str, Any]:
    """
    Synchronous fallback to read curated doctor schema definition
    when called outside async contexts (e.g. legacy test harnesses).
    """
    return _get_curated_context()


def allowed_tables() -> set[str]:
    """Returns only the curated allowed table names (base + schema-qualified) from allowed_tables_file."""
    schema = load_schema()
    names: set[str] = set()
    for k, v in schema.items():
        if k == "value_catalogs" or not isinstance(v, dict):
            continue
        k_lower = k.lower()
        names.add(k_lower)
        names.add(k_lower.split(".")[-1])
    return names


def has_soft_delete(info: dict) -> bool:
    """Returns True only if this table actually has a deleted_at column."""
    return any(c.get("name") == "deleted_at" for c in info.get("columns", []))


def table_to_prompt_block(table: str, info: dict) -> str:
    """Formats a single table's metadata into a compact LLM prompt block."""
    col_strs = []
    for c in info.get("columns", []):
        extras = []
        if c.get("pk"):
            extras.append("PK")
        if c.get("fk"):
            extras.append("FK")
        if c.get("allowed_values"):
            extras.append("values:" + "/".join(str(v) for v in c["allowed_values"]))
        extra_str = f"|{'|'.join(extras)}" if extras else ""
        col_strs.append(f"{c['name']}({c['type']}{extra_str})")
    cols = ", ".join(col_strs)
    soft = " [soft-delete: YES — add deleted_at IS NULL]" if has_soft_delete(info) else " [soft-delete: NO]"
    block = f"- {table}{soft}: {info.get('description', '')}\n  columns: {cols}"
    if info.get("relationships"):
        rels = "; ".join(info["relationships"])
        block += f"\n  relationships: {rels}"
    if info.get("business_rules"):
        rules = "\n    ".join(f"• {r}" for r in info["business_rules"])
        block += f"\n  BUSINESS RULES:\n    {rules}"
    if info.get("example_queries"):
        examples = []
        for eq in info["example_queries"]:
            examples.append(f"Q: {eq['question']}\n    SQL: {eq['sql']}")
        block += "\n  EXAMPLE QUERIES:\n    " + "\n    ".join(examples)
    return block


# ---------------------------------------------------------------------------
# Database-Driven Synonyms Retrieval
# ---------------------------------------------------------------------------
async def query_db_synonyms(words: set[str]) -> list[tuple[str, int]]:
    """
    Queries PostgreSQL public.chatbot_schema_synonyms for keyword matches.
    Supports both exact matching and close fuzzy matching for typos.
    Returns list of (target_table, weight).
    """
    if not words:
        return []

    conn, is_pooled = await _get_db_connection()
    try:
        word_list = list(words)
        rows = await conn.fetch("""
            SELECT keyword, target_table, weight
            FROM public.chatbot_schema_synonyms
            WHERE keyword = ANY($1::text[]);
        """, word_list)

        results = [(r["target_table"], r["weight"]) for r in rows]

        # Fuzzy match fallback for words not directly matched
        matched_kws = {r["keyword"] for r in rows}
        unmatched = [w for w in word_list if w not in matched_kws and len(w) >= 4 and w not in _ROUTER_STOPWORDS]

        if unmatched:
            all_db_kws = await conn.fetch("SELECT DISTINCT keyword, target_table, weight FROM public.chatbot_schema_synonyms;")
            kw_map = {}
            for r in all_db_kws:
                kw_map.setdefault(r["keyword"], []).append((r["target_table"], r["weight"]))

            all_keywords = list(kw_map.keys())
            for u in unmatched:
                close = difflib.get_close_matches(u, all_keywords, n=1, cutoff=0.76)
                if close:
                    results.extend(kw_map[close[0]])

        return results
    except Exception as e:
        logger.warning("Failed querying db synonyms: %s", e)
        return []
    finally:
        if is_pooled:
            from app.db import get_pool
            pool = await get_pool()
            await pool.release(conn)
        else:
            await conn.close()


# ---------------------------------------------------------------------------
# Dynamic Query-Time Value Lookup in Original Master Tables (No RAM Cache)
# ---------------------------------------------------------------------------
async def query_master_values_dynamic(phrases: list[str]) -> list[str]:
    """
    Queries original PostgreSQL master tables dynamically for medicines,
    diseases, comorbidities, and cities.
    Never caches values in RAM; queries live tables on demand.
    """
    if not phrases:
        return []

    conn, is_pooled = await _get_db_connection()
    patterns = [f"%{p}%" for p in phrases if len(p) >= 3]
    if not patterns:
        return []

    try:
        query = """
            SELECT DISTINCT 'dwc_baseline_current_medication' AS target_table
            FROM medicine_generic_master WHERE name ILIKE ANY($1::text[])
            UNION
            SELECT DISTINCT 'dwc_baseline_current_medication' AS target_table
            FROM medicine_brand_master WHERE name ILIKE ANY($1::text[])
            UNION
            SELECT DISTINCT unnest(ARRAY[
                'dwc_baseline_allopathy_diagnosis',
                'dwc_visit_allopathy_diagnosis',
                'rac_baseline_allopathy_diagnosis',
                'rac_visit_allopathy_diagnosis'
            ]) AS target_table
            FROM disease_master WHERE name ILIKE ANY($1::text[])
            UNION
            SELECT DISTINCT unnest(ARRAY[
                'dwc_baseline_comorbidities',
                'dwc_visit_comorbidity',
                'rac_baseline_comorbidities',
                'rac_visit_comorbidities'
            ]) AS target_table
            FROM comorbidity_master WHERE name ILIKE ANY($1::text[])
            UNION
            SELECT DISTINCT 'patient_address_master' AS target_table
            FROM patient_address_master WHERE city ILIKE ANY($1::text[]);
        """
        rows = await conn.fetch(query, patterns)
        return [r["target_table"] for r in rows]
    except Exception as e:
        logger.warning("Dynamic master values lookup error: %s", e)
        return []
    finally:
        if is_pooled:
            from app.db import get_pool
            pool = await get_pool()
            await pool.release(conn)
        else:
            await conn.close()


# ---------------------------------------------------------------------------
# Database-Driven Keyword & Value Router
# ---------------------------------------------------------------------------
async def route_tables_keyword_async(
    question: str,
    schema: dict = None,
    min_score: int | None = None,
    max_tables: int = 12,
) -> tuple[list[str], bool, dict[str, int]]:
    """
    Asynchronous table router driven by PostgreSQL:
    1. Extracts query word tokens and 1-3 word n-grams.
    2. Queries PostgreSQL public.chatbot_schema_synonyms for table mappings.
    3. Queries PostgreSQL master tables dynamically for clinical entity values.
    4. Matches table name stems for direct table references.
    5. Returns tables scoring >= min_score.
    """
    if min_score is None:
        min_score = getattr(settings, "min_score", 3)

    if VAGUE_DATA_PATTERN.match(question.strip()):
        return [], False, {}

    q_words = set(re.findall(r'[a-z0-9]+', question.lower()))
    q_stems = {w.rstrip('s') for w in q_words if len(w) > 2} | q_words

    scores: dict[str, int] = {}

    # 1. Database-driven synonyms match
    synonym_hits = await query_db_synonyms(q_stems)
    for target_tbl, weight in synonym_hits:
        scores[target_tbl] = scores.get(target_tbl, 0) + weight

    # 2. Dynamic master table value search (1-3 word phrases)
    raw_words = re.findall(r'[a-z0-9]+', question.lower())
    phrases = []
    n = len(raw_words)
    for i in range(n):
        for length in (1, 2, 3):
            if i + length <= n:
                phrases.append(" ".join(raw_words[i:i+length]))

    value_hits = await query_master_values_dynamic(phrases)
    for target_tbl in value_hits:
        scores[target_tbl] = scores.get(target_tbl, 0) + 3

    # 3. Direct table name & live column name matching (deduplicated by base_name)
    curated = _get_curated_context()
    target_table_names = {k.split(".")[-1] for k in curated.keys() if k != "value_catalogs" and isinstance(curated[k], dict)}

    # Fetch column names dynamically from PostgreSQL information_schema for active tables
    cols_by_tbl: dict[str, set[str]] = {}
    conn_c, is_pooled_c = await _get_db_connection()
    try:
        col_rows = await conn_c.fetch("""
            SELECT table_name, column_name
            FROM information_schema.columns
            WHERE table_schema IN ('public', 'dwc', 'rac')
              AND table_name = ANY($1::text[]);
        """, list(target_table_names))
        for cr in col_rows:
            tname = cr["table_name"]
            parts = re.findall(r'[a-z0-9]+', cr["column_name"].lower())
            s_set = cols_by_tbl.setdefault(tname, set())
            for p in parts:
                if len(p) > 2:
                    s_set.add(p)
                    s_set.add(p.rstrip('s'))
    except Exception as e:
        logger.warning("Dynamic column scoring lookup failed: %s", e)
    finally:
        if is_pooled_c:
            from app.db import get_pool
            pool = await get_pool()
            await pool.release(conn_c)
        else:
            await conn_c.close()

    # Detect explicit section preferences in the question (e.g. "rac", "visit", "baseline", "dwc")
    wants_rac = "rac" in q_words
    wants_dwc = "dwc" in q_words
    wants_visit = "visit" in q_stems
    wants_baseline = "baseline" in q_stems

    for base_name in target_table_names:
        tbl_words = set(re.findall(r'[a-z0-9]+', base_name.lower()))
        tbl_stems = {w.rstrip('s') for w in tbl_words} | tbl_words
        matches_name = q_stems & tbl_stems
        if not matches_name and tbl_stems:
            for w in q_stems:
                if len(w) >= 4 and w not in _ROUTER_STOPWORDS:
                    close = difflib.get_close_matches(w, tbl_stems, n=1, cutoff=0.78)
                    if close:
                        matches_name.add(close[0])
                        break
        if matches_name:
            scores[base_name] = scores.get(base_name, 0) + (len(matches_name) * 3)

        # Score matching column names (+1 each)
        col_stems = cols_by_tbl.get(base_name, set())
        if col_stems:
            col_hits = q_stems & col_stems
            if col_hits:
                scores[base_name] = scores.get(base_name, 0) + len(col_hits)

        # Boost tables matching explicit section qualifiers (only if table already has >0 relevance)
        # Keep boost at +2 so generic section words like "baseline" don't crowd out specific lookup masters (e.g. disease_group_master)
        if scores.get(base_name, 0) > 0:
            if wants_rac and base_name.startswith("rac_"):
                scores[base_name] += 3
            if wants_dwc and base_name.startswith("dwc_"):
                scores[base_name] += 3
            if wants_visit and "_visit_" in base_name:
                scores[base_name] += 2
            if wants_baseline and "_baseline_" in base_name:
                scores[base_name] += 2

    # Filter tables with score >= min_score
    passed = [(tbl, s) for tbl, s in scores.items() if s >= min_score]
    passed.sort(key=lambda x: -x[1])

    kept_tables = [tbl for tbl, _ in passed[:max_tables]]
    is_sure = len(kept_tables) > 0

    return kept_tables, is_sure, scores


def route_tables_keyword(
    question: str,
    schema: dict = None,
    min_score: int | None = None,
    max_tables: int = 12,
) -> tuple[list[str], bool, dict[str, int]]:
    """Synchronous wrapper for route_tables_keyword_async to support sync test suites."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None

    if loop and loop.is_running():
        # Inside existing event loop, create task or run
        import concurrent.futures
        with concurrent.futures.ThreadPoolExecutor() as executor:
            future = executor.submit(asyncio.run, route_tables_keyword_async(question, schema, min_score, max_tables))
            return future.result()
    else:
        return asyncio.run(route_tables_keyword_async(question, schema, min_score, max_tables))


class NoClearTableError(Exception):
    """Raised when neither router nor LLM fallback can identify a clear table."""
    pass


_ROUTER_STOPWORDS = {
    "there", "here", "what", "when", "where", "which", "with", "from", "this", "that",
    "these", "those", "they", "them", "their", "have", "been", "were", "will", "would",
    "could", "should", "about", "hello", "please", "help", "show", "give", "list",
    "tell", "many", "much", "more", "some", "each", "only", "both", "also", "just",
}


VAGUE_DATA_PATTERN = re.compile(
    r'^(?:'
    r'(?:please\s+)?(?:give\s+me|show\s+me|show|get|fetch|list|display|view)?\s*(?:the|all|any|some)?\s*(?:data|records|info|information|details)\s*(?:please)?'
    r'|(?:hi|hello|hey|hi\s+there|hello\s+there|good\s+(?:morning|afternoon|evening)|help(?:\s+me)?)\s*[!?.]*'
    r')$',
    re.IGNORECASE
)


# ---------------------------------------------------------------------------
# LLM Fallback with Database Metadata Validation
# ---------------------------------------------------------------------------
async def pick_tables_via_llm_fallback(question: str) -> list[str]:
    """
    LLM Fallback Router:
    Triggered only when keyword and synonym matching confidence is insufficient.
    Retrieves broader table descriptions, asks the LLM to suggest relevant tables,
    and STRICTLY validates the selection against actual PostgreSQL database metadata.
    """
    if VAGUE_DATA_PATTERN.match(question.strip()):
        return []

    descriptions = await get_broader_table_descriptions(question=question, max_candidates=40)
    catalog_lines = [f"- {t}: {d}" for t, d in descriptions]
    catalog_text = "\n".join(catalog_lines)

    from openai import AsyncOpenAI
    client = AsyncOpenAI(api_key=settings.openai_api_key, base_url=settings.openai_base_url or None)

    prompt = f"""You are a database table routing expert for Rasayu Clinic.
Given the user question and the table catalog below, return ONLY a JSON array of the most relevant 1 to 3 table names required to answer the question.
CRITICAL: If the user question is vague, generic (such as "give me data", "show data", "records", "details"), or does not clearly match any table in the catalog, DO NOT guess or default to any table. Return an empty array: []

Catalog:
{catalog_text}

User Question: {question}

Return format: ["table_1", "table_2"] or []"""

    try:
        resp = await client.chat.completions.create(
            model=settings.openai_model,
            temperature=0,
            messages=[{"role": "user", "content": prompt}],
        )
        content = resp.choices[0].message.content.strip()
        match = re.search(r'\[.*\]', content, re.DOTALL)
        if match:
            suggested = json.loads(match.group())
            # Strictly validate suggested tables against actual PostgreSQL information_schema
            validated = await validate_tables_against_db(suggested)
            return validated
    except Exception as e:
        logger.warning("LLM fallback table routing failed: %s", e)

    return []


def expand_fk_joined_tables(picked_tables: set[str], schema: dict = None) -> set[str]:
    """Preserves graph-based join resolution compatibility."""
    expanded, _, _ = resolve_joins(picked_tables, schema or load_schema())
    return expanded or set(picked_tables)


# ---------------------------------------------------------------------------
# On-Demand Schema Assembly & Prompt Construction
# ---------------------------------------------------------------------------
async def get_routed_schema_prompt_with_meta(question: str) -> tuple[str, str]:
    """
    End-to-End On-Demand Schema Retrieval returning (schema_prompt, routing_method):
    1. Routes tables using PostgreSQL database synonyms and master table lookups.
    2. Uses LLM fallback with DB validation if confidence is insufficient.
    3. Fetches live PostgreSQL metadata (including FKs) for picked tables + bridge tables.
    4. Resolves multi-hop JOIN paths along verified PostgreSQL + curated foreign keys.
    5. Returns compact prompt with verified JOIN conditions and column enum profiles.
    """
    picked_tables, is_sure, scores = await route_tables_keyword_async(
        question,
        min_score=getattr(settings, "min_score", 3),
        max_tables=12,
    )

    if is_sure:
        picked = set(picked_tables)
        routing_method = "Keyword / Synonym Matching"
    else:
        llm_picked = await pick_tables_via_llm_fallback(question)
        picked = set(llm_picked) if llm_picked else set()
        routing_method = "LLM Fallback"

    if not picked:
        raise NoClearTableError("No clear table found for query by router or validated LLM fallback")

    # Fetch live metadata for picked tables + core bridge tables so resolve_joins uses live PostgreSQL FKs
    bridge_candidates = list(picked | {"patient_master", "rac_visit_master", "dwc_visit_header"})
    live_meta = await fetch_table_metadata(bridge_candidates)
    # Merge with curated context for any extra domain relationships
    merged_meta = dict(_get_curated_context())
    merged_meta.update(live_meta)

    final_tables, join_instructions, _ = resolve_joins(picked, merged_meta)

    # Fetch any newly added bridge/target tables that weren't in the initial fetch
    missing_tables = [t for t in final_tables if t.split(".")[-1] not in live_meta and t not in live_meta]
    if missing_tables:
        live_meta.update(await fetch_table_metadata(missing_tables))

    # Format schema blocks
    blocks = []
    seen = set()
    for t in final_tables:
        base_t = t.split(".")[-1]
        if base_t in seen:
            continue
        seen.add(base_t)
        info = live_meta.get(t) or live_meta.get(base_t)
        if info:
            blocks.append(table_to_prompt_block(base_t, info))

    if join_instructions:
        join_header = "EXPLICIT JOIN CONDITIONS (Use these exact foreign key relationships):\n" + "\n".join(f"• {ji}" for ji in join_instructions)
        return f"{join_header}\n\n" + "\n".join(blocks), routing_method

    return "\n".join(blocks), routing_method


async def get_routed_schema_prompt(question: str) -> str:
    """Returns only the routed schema prompt string."""
    prompt, _ = await get_routed_schema_prompt_with_meta(question)
    return prompt


def relevant_schema_prompt(question: str) -> str:
    """Synchronous fallback using on-demand schema fetch."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None

    if loop and loop.is_running():
        import concurrent.futures
        with concurrent.futures.ThreadPoolExecutor() as executor:
            future = executor.submit(asyncio.run, get_routed_schema_prompt(question))
            return future.result()
    else:
        return asyncio.run(get_routed_schema_prompt(question))
