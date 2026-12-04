"""
Hybrid Schema Retrieval Engine (NO LLM calls).
Combines:
  - Vector cosine similarity (pgvector in-DB when available, numpy matrix cache otherwise)
  - PostgreSQL Full-Text Search (tsvector)
  - Value index (pg_trgm on chatbot.catalog_values)
  - Synonyms (chatbot.catalog_synonyms)
  - Verified examples (chatbot.catalog_examples)
Fuses scores with Reciprocal Rank Fusion (RRF), prunes by domain, prefers unified views,
expands join paths via catalog_fks, and returns top <= 8 tables with confidence.
"""
from __future__ import annotations

import fnmatch
from pathlib import Path
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import numpy as np

from app.catalog.joins import METADATA_FK_COLUMNS, covered_by_views, select_join_context
from app.catalog.models import (
    is_narrative_field,
    CatalogColumn,
    CatalogExample,
    CatalogFK,
    CatalogTable,
    RetrievalResult,
    RetrievedTable,
)
from app.catalog.requirements import Coverage, cover_query_sections
from app.catalog.value_index import search_values
from app.core.config import settings
from app.core.db import get_pool
from app.llm.schemas import CarriedFilters, QuerySection

logger = logging.getLogger("sql_chatbot.catalog.retrieval")


class _CatalogCache:
    """In-memory catalog mirror keyed by catalog_version for <150ms retrieval at 600+ tables."""

    def __init__(self) -> None:
        self.version: str = ""
        self.tables: dict[str, CatalogTable] = {}
        self.fks: list[CatalogFK] = []
        self.synonyms: dict[str, list[tuple[str, int]]] = {}
        self.examples: list[CatalogExample] = []
        self.emb_names: list[str] = []
        self.emb_matrix: np.ndarray | None = None
        self.patient_root: str = ""
        self.security_tables: set[str] = set()
        self.one_to_many_tables: set[str] = set()
        self.view_sources: dict[str, set[str]] = {}
        self.base_to_views: dict[str, list[str]] = {}
        self.scopes: set[str] = set()
        self.last_version_check: float = 0.0
        # Pre-computed per-table token sets for fast O(1) lexical scoring
        # Maps table_name -> (name_stems, all_text_words, col_words, is_view)
        self.table_tokens: dict[str, tuple[set[str], set[str], set[str], bool]] = {}
        # O(1) set version of emb_names for fast pre-filter membership checks
        self.emb_name_set: set[str] = set()

    def clear(self) -> None:
        self.version = ""


_cache = _CatalogCache()


def invalidate_retrieval_cache() -> None:
    _cache.clear()


def detect_explicit_scope(
    question: str,
    cache: _CatalogCache,
    carried_filters: CarriedFilters | None = None,
) -> bool:
    """Detect clinic/schema scope from carried_filters or exact whole-token match in catalog_scopes (scope_type IN ('clinic','schema'))."""
    if carried_filters and (carried_filters.clinic or getattr(carried_filters, "scope", None)):
        return True
    if not cache.scopes:
        return False
    tokens = re.findall(r"[a-z0-9_]+", (question or "").lower())
    return any(tok in cache.scopes for tok in tokens)


_BASELINE_SCOPE_RE = re.compile(
    r"\b(?:baseline|at\s+registration|at\s+enrollment|initial\s+(?:diagnosis|comorbidity|comorbidities|history|medication|medications|chemo|chemotherapy|radiation|surgery|surgical))\b",
    re.IGNORECASE,
)
_VISIT_SCOPE_RE = re.compile(
    r"\b(?:visits?|follow[\s-]?ups?|opd|intervisit|present\s+complaints?|admission\s+records?|medical\s+events?|clinical\s+response|next\s+follow[\s-]?up|latest\s+visit)\b",
    re.IGNORECASE,
)

_RETRIEVAL_STOPWORDS = {
    "a", "an", "the", "of", "in", "on", "for", "to", "with", "and", "or", "is", "are",
    "was", "were", "be", "been", "being", "have", "has", "had", "having", "do", "does",
    "did", "show", "list", "give", "get", "find", "tell", "me", "all", "how", "many",
    "which", "who", "what", "when", "where", "why", "from", "by", "per", "about",
    "patient", "patients", "record", "records", "detail", "details", "data", "info",
    "information", "live", "living", "stay", "staying", "number", "count", "total",
    "only", "without", "missing", "none", "no", "not",
}


def detect_record_scope(question: str) -> str | None:
    """Detect explicit baseline vs visit/follow-up scope from the question."""
    q = (question or "").strip()
    has_base = bool(_BASELINE_SCOPE_RE.search(q))
    has_visit = bool(_VISIT_SCOPE_RE.search(q))
    if has_base and not has_visit:
        return "baseline"
    if has_visit and not has_base:
        return "visit"
    return None


def effective_record_scope(question: str) -> str | None:
    """Return the configured fixed record scope, or the scope stated in the question."""
    return settings.nl2sql_record_scope or detect_record_scope(question)


def record_scope_conflict(question: str) -> str | None:
    """Return the requested scope when it contradicts the configured fixed record scope."""
    fixed = settings.nl2sql_record_scope
    requested = detect_record_scope(question)
    return requested if fixed and requested and requested != fixed else None


async def _ensure_cache_loaded() -> _CatalogCache:
    now = time.monotonic()
    if _cache.version and _cache.tables and (now - _cache.last_version_check) < settings.cache_version_check_seconds:
        return _cache
    pool = await get_pool()
    async with pool.acquire() as conn:
        ver = await conn.fetchval("SELECT value FROM chatbot.catalog_meta WHERE key = 'catalog_version';") or "unbuilt"
        if _cache.version == ver and _cache.tables:
            _cache.last_version_check = time.monotonic()
            return _cache

        t_rows = await conn.fetch(
            """
            SELECT table_name, schema_name, domain, kind, description, description_source,
                   reviewed, business_rules, display_columns, is_active_col, twin_group, row_count, embedding
            FROM chatbot.catalog_tables;
            """
        )
        c_rows = await conn.fetch(
            """
            SELECT table_name, column_name, data_type, role, is_pk, is_fk, is_array,
                   is_sensitive, description, allowed_values, is_nullable
            FROM chatbot.catalog_columns
            ORDER BY table_name, is_pk DESC, column_name;
            """
        )
        fk_rows = await conn.fetch(
            "SELECT src_table, src_column, dst_table, dst_column, is_one_to_many FROM chatbot.catalog_fks;"
        )
        syn_rows = await conn.fetch(
            "SELECT keyword, target_table, weight FROM chatbot.catalog_synonyms;"
        )
        ex_rows = await conn.fetch(
            "SELECT question, sql, tables FROM chatbot.catalog_examples WHERE verified = TRUE AND (COALESCE(source, '') NOT LIKE 'feedback_verified%' OR source = 'feedback_verified:' || (SELECT value FROM chatbot.catalog_meta WHERE key = 'catalog_version'));"
        )
        try:
            vs_rows = await conn.fetch(
                "SELECT view_name, base_table FROM chatbot.catalog_view_sources;"
            )
        except Exception:
            vs_rows = []
        try:
            sc_rows = await conn.fetch(
                "SELECT scope_value FROM chatbot.catalog_scopes WHERE scope_type IN ('clinic', 'schema');"
            )
        except Exception:
            sc_rows = []

    import json

    cols_by_tbl: dict[str, list[CatalogColumn]] = {}
    for cr in c_rows:
        av = cr["allowed_values"]
        if isinstance(av, str):
            av = json.loads(av)
        cols_by_tbl.setdefault(cr["table_name"], []).append(
            CatalogColumn(
                table_name=cr["table_name"],
                column_name=cr["column_name"],
                data_type=cr["data_type"],
                role=cr["role"] or "category",
                is_pk=bool(cr["is_pk"]),
                is_nullable=cr["is_nullable"],
                is_fk=bool(cr["is_fk"]),
                is_array=bool(cr["is_array"]),
                is_sensitive=bool(cr["is_sensitive"]),
                description=cr["description"] or "",
                allowed_values=av,
            )
        )

    tables: dict[str, CatalogTable] = {}
    emb_names: list[str] = []
    emb_vecs: list[list[float]] = []
    patient_root = ""
    security_tables: set[str] = set()

    for tr in t_rows:
        tname = tr["table_name"]
        rules = tr["business_rules"]
        if isinstance(rules, str):
            rules = json.loads(rules)
        ct = CatalogTable(
            table_name=tname,
            schema_name=tr["schema_name"],
            domain=tr["domain"],
            kind=tr["kind"],
            description=tr["description"],
            description_source=tr["description_source"],
            reviewed=bool(tr["reviewed"]),
            business_rules=rules or [],
            display_columns=list(tr["display_columns"] or []),
            is_active_col=bool(tr["is_active_col"]),
            twin_group=tr["twin_group"],
            row_count=tr["row_count"],
            columns=cols_by_tbl.get(tname, []),
        )
        tables[tname] = ct
        if ct.kind == "patient_root":
            patient_root = tname
        if ct.kind == "security":
            security_tables.add(tname)

        raw_emb = tr["embedding"]
        if raw_emb is not None:
            vec = list(raw_emb) if not isinstance(raw_emb, str) else json.loads(raw_emb)
            if vec:
                emb_names.append(tname)
                emb_vecs.append(vec)

    fks = [
        CatalogFK(
            src_table=fr["src_table"],
            src_column=fr["src_column"],
            dst_table=fr["dst_table"],
            dst_column=fr["dst_column"],
            is_one_to_many=bool(fr["is_one_to_many"]),
            is_array=any(
                column.column_name == fr["src_column"] and column.is_array
                for column in (tables[fr["src_table"]].columns if fr["src_table"] in tables else [])
            ),
        )
        for fr in fk_rows
    ]
    one_to_many = {fk.src_table for fk in fks if fk.is_one_to_many}

    synonyms: dict[str, list[tuple[str, int]]] = {}
    for sr in syn_rows:
        synonyms.setdefault(sr["keyword"].lower(), []).append((sr["target_table"].lower(), int(sr["weight"])))

    examples = [
        CatalogExample(question=er["question"], sql=er["sql"], tables=list(er["tables"] or []))
        for er in ex_rows
    ]

    # Pre-compute per-table token sets once at cache-load time
    # so the per-query lexical loop only does fast set intersections
    table_tokens: dict[str, tuple[set[str], set[str], set[str], bool]] = {}
    for tname, ct in tables.items():
        if ct.kind == "security":
            continue
        name_words = set(re.findall(r"[a-z0-9]+", tname.lower()))
        name_stems = ({w.rstrip("s") for w in name_words if len(w) > 3} | name_words) - _RETRIEVAL_STOPWORDS
        t_words = (
            set(re.findall(r"[a-z0-9]+", f"{tname.replace('_', ' ')} {ct.domain} {ct.description or ''}".lower()))
            - _RETRIEVAL_STOPWORDS
        )
        col_words = {c.column_name.lower() for c in ct.columns} - _RETRIEVAL_STOPWORDS
        table_tokens[tname] = (name_stems, t_words, col_words, ct.kind == "view")

    _cache.version = ver
    _cache.tables = tables
    _cache.table_tokens = table_tokens
    _cache.fks = fks
    _cache.synonyms = synonyms
    _cache.examples = examples
    _cache.emb_names = emb_names
    _cache.emb_name_set = set(emb_names)
    if emb_vecs:
        mat = np.array(emb_vecs, dtype=np.float32)
        norms = np.linalg.norm(mat, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        _cache.emb_matrix = mat / norms
    else:
        _cache.emb_matrix = None
    _cache.patient_root = patient_root
    _cache.security_tables = security_tables
    _cache.one_to_many_tables = one_to_many
    view_sources: dict[str, set[str]] = {}
    base_to_views: dict[str, list[str]] = {}
    for vr in vs_rows:
        vn = vr["view_name"].lower()
        bt = vr["base_table"].lower()
        # Clinical fact tables & patient_root covered by unified views (Fix 4)
        if bt in tables and tables[bt].kind in ("table", "patient_root"):
            view_sources.setdefault(vn, set()).add(bt)
            base_to_views.setdefault(bt, [])
            if vn not in base_to_views[bt]:
                base_to_views[bt].append(vn)
    _cache.view_sources = view_sources
    _cache.base_to_views = base_to_views
    _cache.scopes = {str(r["scope_value"]).strip().lower() for r in sc_rows if r["scope_value"]}
    _cache.last_version_check = time.monotonic()
    return _cache


async def get_security_tables() -> set[str]:
    c = await _ensure_cache_loaded()
    return c.security_tables


async def get_one_to_many_tables() -> set[str]:
    c = await _ensure_cache_loaded()
    return c.one_to_many_tables


_scope_file_cache: tuple[str, float, frozenset[str]] | None = None


def _load_scope_file(path: str) -> frozenset[str]:
    """Read an exact table list (one name per line, '#' comments), cached by modification time."""
    global _scope_file_cache
    mtime = Path(path).stat().st_mtime
    if _scope_file_cache and _scope_file_cache[:2] == (path, mtime):
        return _scope_file_cache[2]
    names = frozenset(
        line.split("#", 1)[0].strip().split(".")[-1].lower()
        for line in Path(path).read_text(encoding="utf-8").splitlines()
    ) - {""}
    _scope_file_cache = (path, mtime, names)
    return names


def get_scoped_tables(cache: _CatalogCache) -> set[str] | None:
    if settings.catalog_scope_file:
        listed = _load_scope_file(settings.catalog_scope_file)
        absent = sorted(listed - set(cache.tables))
        if absent:
            logger.warning("Scope file lists %d names missing from the catalog: %s", len(absent), absent[:10])
        return {t for t in listed if t in cache.tables and cache.tables[t].kind != "security"}
    raw = (getattr(settings, "catalog_scope_patterns", "") or "").strip()
    if not raw:
        return None
    patterns = [p.strip().lower() for p in raw.split(",") if p.strip()]
    if not patterns:
        return None
    non_sec = {t for t, ct in cache.tables.items() if ct.kind != "security"}
    core = {t for t in non_sec if any(fnmatch.fnmatch(t.lower(), pat) for pat in patterns)}
    joins = {fk.dst_table for fk in cache.fks if fk.src_table in core} & non_sec
    patient_children = {
        fk.src_table for fk in cache.fks
        if cache.patient_root and fk.dst_table == cache.patient_root and fk.src_table.startswith("patient_")
    } & non_sec
    return core | joins | patient_children


async def retrieve_schema(
    standalone_question: str,
    carried_filters: CarriedFilters | None = None,
    query_embedding: list[float] | None = None,
    max_tables: int | None = None,
    raw_question: str | None = None,
    extra_evidence_tables: list[str] | None = None,
    *,
    semantic_retrieval: bool = True,
    value_retrieval: bool = True,
) -> RetrievalResult:
    t0 = time.perf_counter()
    cache = await _ensure_cache_loaded()
    allowed_scope = get_scoped_tables(cache)
    limit = min(max_tables or 10, 20)
    # Reuse the pre-computed emb_name_set; rebuild only if stress-test has extended emb_names
    emb_name_set = cache.emb_name_set if len(cache.emb_name_set) == len(cache.emb_names) else set(cache.emb_names)
    if not semantic_retrieval:
        query_embedding = None
        emb_name_set = set()
    combined_q = f"{standalone_question} {raw_question or ''}".strip()
    q_clean = re.sub(r"<[A-Z_]+_\d+>", " ", combined_q.lower())
    q_words = set(re.findall(r"[a-z0-9_]+", q_clean))
    q_stems = {w.rstrip("s") for w in q_words if len(w) > 3} | q_words
    q_content_stems = {w for w in q_stems if w not in _RETRIEVAL_STOPWORDS}
    if not q_content_stems:
        q_content_stems = q_stems
    record_scope = effective_record_scope(combined_q)

    rrf_scores: dict[str, float] = {}
    evidence: dict[str, list[str]] = {}

    def _add_score(tbl: str, pts: float, ev: str) -> None:
        if tbl not in cache.tables or cache.tables[tbl].kind == "security":
            return
        if allowed_scope is not None and tbl not in allowed_scope:
            return
        rrf_scores[tbl] = rrf_scores.get(tbl, 0.0) + pts
        evidence.setdefault(tbl, []).append(ev)

    for table in dict.fromkeys(name.rsplit(".", 1)[-1].lower() for name in extra_evidence_tables or []):
        _add_score(table, 0.25, "linked_entity")
        for fk in cache.fks:
            if fk.dst_table == table:
                _add_score(fk.src_table, 0.15, f"linked_fk:{table}")

    # 1. Synonyms (exact + stemmed)
    for w in q_stems:
        for tbl, weight in cache.synonyms.get(w, []):
            _add_score(tbl, 0.05 * weight, f"synonym:{w}")

    # 1b. Direct table-name token match for specific entity tables (e.g. contact -> patient_contact_master)
    _generic_tbl_tokens = {"master", "all", "v", "dwc", "rac", "baseline", "visit", "patient", "details", "history", "summary", "type", "mode", "status"}
    for tbl, ct in cache.tables.items():
        if ct.kind == "security":
            continue
        tbl_tokens = [w for w in tbl.lower().split("_") if len(w) >= 3 and w not in _generic_tbl_tokens]
        hits = [w for w in tbl_tokens if w in q_content_stems]
        if hits:
            _add_score(tbl, 0.25 * len(hits), f"table_token:{','.join(sorted(hits))}")

    # 2 & 3b. Value index (trigram) + PostgreSQL Full-Text Search (tsvector) in parallel
    import asyncio

    async def _fetch_val_matches():
        if not value_retrieval:
            return []
        try:
            return await search_values(q_clean, limit=8)
        except Exception:
            return []

    async def _fetch_fts_matches():
        try:
            fts_query = " ".join(sorted(q_content_stems)[:12])
            if not fts_query:
                return []
            pool = await get_pool()
            async with pool.acquire() as conn:
                return await conn.fetch(
                    """
                    SELECT table_name,
                           ts_rank_cd(
                               to_tsvector('english', replace(table_name, '_', ' ') || ' ' || domain || ' ' || description),
                               websearch_to_tsquery('english', $1)
                           ) AS rnk
                    FROM chatbot.catalog_tables
                    WHERE kind != 'security'
                      AND to_tsvector('english', replace(table_name, '_', ' ') || ' ' || domain || ' ' || description)
                          @@ websearch_to_tsquery('english', $1)
                    ORDER BY rnk DESC
                    LIMIT 20;
                    """,
                    fts_query,
                )
        except Exception:
            return []

    async def _fetch_column_matches():
        if not q_content_stems:
            return []
        search = " OR ".join(sorted(q_content_stems)[:12])
        try:
            pool = await get_pool()
            async with pool.acquire() as conn:
                return await conn.fetch(
                    """
                    SELECT c.table_name, c.column_name,
                           ts_rank_cd(c.search_document, websearch_to_tsquery('english', $1)) AS rank
                    FROM chatbot.catalog_columns c
                    JOIN chatbot.catalog_tables t USING (table_name)
                    WHERE NOT c.is_sensitive AND t.kind <> 'security'
                      AND c.search_document @@ websearch_to_tsquery('english', $1)
                    ORDER BY rank DESC, c.table_name, c.column_name
                    LIMIT 30;
                    """,
                    search,
                )
        except Exception:
            return []

    async def _fetch_semantic_columns():
        if not query_embedding:
            return []
        vector = "[" + ",".join(f"{float(value):.6f}" for value in query_embedding) + "]"
        try:
            pool = await get_pool()
            async with pool.acquire() as conn:
                return await conn.fetch(
                    """
                    SELECT c.table_name, c.column_name
                    FROM chatbot.catalog_columns c
                    JOIN chatbot.catalog_tables t USING (table_name)
                    WHERE NOT c.is_sensitive AND t.kind <> 'security' AND c.embedding IS NOT NULL
                    ORDER BY c.embedding <=> $1::vector
                    LIMIT 20;
                    """,
                    vector,
                )
        except Exception:
            return []

    vector_disabled = False
    async def _fetch_embedding_and_semantic_columns():
        nonlocal query_embedding, vector_disabled
        if not semantic_retrieval:
            return []
        if cache.emb_matrix is None:
            vector_disabled = True
            logger.warning("Vector scoring disabled: no table embeddings in catalog cache.")
            return []
        if query_embedding is None and (settings.openai_api_key or "").strip():
            try:
                from app.llm.client import llm_client
                query_embedding = await asyncio.wait_for(
                    llm_client.embed_text_cached(standalone_question), timeout=2.5
                )
            except Exception:
                query_embedding = None
        if not query_embedding:
            vector_disabled = True
            logger.warning("Vector scoring disabled: query embedding unavailable.")
            return []
        try:
            pool = await get_pool()
            vector = "[" + ",".join(f"{float(v):.6f}" for v in query_embedding) + "]"
            async with pool.acquire() as conn:
                return await conn.fetch(
                    """
                    SELECT c.table_name, c.column_name
                    FROM chatbot.catalog_columns c
                    JOIN chatbot.catalog_tables t USING (table_name)
                    WHERE NOT c.is_sensitive AND t.kind <> 'security' AND c.embedding IS NOT NULL
                    ORDER BY c.embedding <=> $1::vector
                    LIMIT 20;
                    """,
                    vector,
                )
        except Exception:
            return []

    val_matches, fts_rows, column_matches, semantic_columns = await asyncio.gather(
        _fetch_val_matches(), _fetch_fts_matches(), _fetch_column_matches(), _fetch_embedding_and_semantic_columns(),
    )
    scored_column_tables: set[str] = set()
    for rank, match in enumerate([*column_matches, *semantic_columns]):
        table = match["table_name"]
        boost = 1.0 / (60 + rank) if table not in scored_column_tables else 0.0
        _add_score(table, boost, f'column:{match["column_name"]}')
        scored_column_tables.add(table)
    for vm in val_matches:
        if is_narrative_field(vm.target_column):
            continue
        t_base = vm.target_table.split(".")[-1].lower()
        _add_score(t_base, 0.12 * vm.similarity, f"value:{vm.value}")
        for fk in cache.fks:
            if fk.dst_table == t_base:
                _add_score(fk.src_table, 0.08 * vm.similarity, f"fk_value:{vm.value}")

    for rank, fr in enumerate(fts_rows):
        _add_score(fr["table_name"], 1.0 / (60 + rank), f"fts:{float(fr['rnk']):.2f}")

    # 3. Lexical + column-name scoring across all tables (fast in-memory at 600+ tables)
    # Uses pre-computed token sets from cache.table_tokens (populated at cache-load time).
    # Falls back to on-the-fly computation only for tables not in the pre-computed index
    # (e.g. tables injected directly into cache.tables during testing).
    lex_ranked: list[tuple[float, str]] = []
    for tname, ct in cache.tables.items():
        if ct.kind == "security":
            continue
        tok = cache.table_tokens.get(tname)
        if tok is not None:
            name_stems, t_words, col_words, is_view = tok
        else:
            # Fallback for tables not pre-indexed (e.g. stress-test injections)
            name_words = set(re.findall(r"[a-z0-9]+", tname.lower()))
            name_stems = ({w.rstrip("s") for w in name_words if len(w) > 3} | name_words) - _RETRIEVAL_STOPWORDS
            # Fast pre-filter: skip expensive description/column parsing when name has no overlap
            # AND the table has an embedding (vector search will handle it)
            if not (q_content_stems & name_stems) and tname in emb_name_set:
                continue
            t_words = (
                set(re.findall(r"[a-z0-9]+", f"{tname.replace('_', ' ')} {ct.domain} {ct.description or ''}".lower()))
                - _RETRIEVAL_STOPWORDS
            )
            col_words = {c.column_name.lower() for c in ct.columns} - _RETRIEVAL_STOPWORDS
            is_view = ct.kind == "view"
        name_overlap = len(q_content_stems & name_stems)
        t_overlap = len(q_content_stems & t_words)
        c_overlap = len(q_content_stems & col_words)
        score = name_overlap * 3.0 + t_overlap * 1.5 + c_overlap * 1.0
        if is_view and t_overlap > 0:
            score += 0.8
        if score > 0:
            lex_ranked.append((score, tname))

    lex_ranked.sort(reverse=True)
    for rank, (lex_sc, tname) in enumerate(lex_ranked[:30]):
        _add_score(tname, (1.0 / (60 + rank)) + min(0.15, lex_sc * 0.015), "lexical")

    # 4. Vector similarity (if query_embedding provided & catalog embeddings exist)
    if query_embedding and cache.emb_matrix is not None:
        qv = np.array(query_embedding, dtype=np.float32)
        qn = np.linalg.norm(qv)
        if qn > 0:
            sims = cache.emb_matrix @ (qv / qn)
            top_idx = np.argsort(-sims)[:30]
            for rank, idx in enumerate(top_idx):
                if sims[idx] > 0.20:
                    _add_score(cache.emb_names[idx], 1.0 / (60 + rank), f"vector:{sims[idx]:.2f}")

    # Examples are instructional evidence only. They must not drive table selection.
    scored_examples: list[CatalogExample] = []
    observed_examples: set[tuple[str, ...]] = set()
    for ex in cache.examples:
        ew = set(re.findall(r"[a-z0-9]+", ex.question.lower())) - _RETRIEVAL_STOPWORDS
        overlap = q_content_stems & ew
        tags = tuple(sorted(set(ex.tables)))
        if not tags or tags in observed_examples or not ew or len(overlap) < 2:
            continue
        if len(overlap) / len(ew) >= 0.6:
            scored_examples.append(ex.model_copy(update={"score": len(overlap) / len(ew)}))
            observed_examples.add(tags)
    scored_examples.sort(key=lambda example: example.score, reverse=True)

    # 5b. Baseline vs Visit scope adjustment (derived from catalog metadata)
    if record_scope == "baseline":
        for tname in list(rrf_scores.keys()):
            ct = cache.tables.get(tname)
            if not ct:
                continue
            tl = tname.lower()
            dl = (ct.description or "").lower()
            is_visit_tbl = (ct.domain == "visits" or "_visit" in tl or tl.startswith("v_visit") or tl == "v_latest_visit")
            is_base_tbl = ("_baseline" in tl or "baseline" in dl)
            if is_visit_tbl and not is_base_tbl:
                rrf_scores[tname] *= 0.25
                evidence.setdefault(tname, []).append("scope_penalty:visit_in_baseline_query")
            elif is_base_tbl:
                rrf_scores[tname] += 0.12
                evidence.setdefault(tname, []).append("scope_boost:baseline")
    elif record_scope == "visit":
        for tname in list(rrf_scores.keys()):
            ct = cache.tables.get(tname)
            if not ct:
                continue
            tl = tname.lower()
            dl = (ct.description or "").lower()
            is_visit_tbl = (ct.domain == "visits" or "_visit" in tl or tl.startswith("v_visit") or tl == "v_latest_visit" or "visit" in dl or "follow-up" in dl)
            is_base_only = ("_baseline" in tl)
            if is_base_only:
                rrf_scores[tname] *= 0.25
                evidence.setdefault(tname, []).append("scope_penalty:baseline_in_visit_query")
            elif is_visit_tbl:
                rrf_scores[tname] += 0.12
                evidence.setdefault(tname, []).append("scope_boost:visit")

    # 5c. Explicit schema/clinic scope boost (metadata-driven via cache.scopes & ct.schema_name)
    explicit_schemas = q_words & cache.scopes
    if carried_filters and carried_filters.clinic:
        c_low = carried_filters.clinic.strip().lower()
        if c_low in cache.scopes:
            explicit_schemas.add(c_low)
    if explicit_schemas:
        for tname in list(rrf_scores.keys()):
            ct = cache.tables.get(tname)
            if not ct:
                continue
            sc = (ct.schema_name or "").lower()
            if sc in explicit_schemas:
                rrf_scores[tname] += 0.15
                evidence.setdefault(tname, []).append(f"schema_boost:{sc}")
            elif sc in cache.scopes and sc not in explicit_schemas:
                rrf_scores[tname] *= 0.25
                evidence.setdefault(tname, []).append(f"schema_penalty:{sc}")

    # 5d. Data-aware down-weighting for empty tables (row_count == 0) unless explicitly named (Fix 1)
    for tname in list(rrf_scores.keys()):
        ct = cache.tables.get(tname)
        if ct and ct.row_count == 0:
            t_parts = [p for p in tname.lower().split("_") if p not in ("dwc", "rac", "public")]
            explicitly_named = (
                (tname.lower() in q_clean)
                or (tname.replace("_", " ").lower() in q_clean)
                or (len(t_parts) >= 2 and all(p in q_words for p in t_parts))
            )
            if not explicitly_named:
                rrf_scores[tname] *= 0.20
                evidence.setdefault(tname, []).append("empty_table_penalty")

    # Check confidence before expansion
    top_score = max(rrf_scores.values()) if rrf_scores else 0.0
    if not rrf_scores or top_score < 0.02:
        # Low confidence -> return top domain candidates as clarification options
        domain_opts = sorted({
            ct.domain.replace("_", " ").title()
            for ct in cache.tables.values()
            if ct.kind not in ("security", "lookup", "master") and ct.domain and ct.domain != "general"
        })[:4]
        return RetrievalResult(
            confidence=0.0,
            needs_clarification=True,
            clarification_options=domain_opts or ["Patient summary", "Clinical records"],
            latency_ms=int((time.perf_counter() - t0) * 1000),
            vector_disabled=vector_disabled,
        )

    # 6. View lineage replacement (B5): replace covered base tables with their unified view
    #    when no clinic is explicit, OR when the covering view itself exposes `clinic_name`.
    clinic_explicit = detect_explicit_scope(q_clean, cache, carried_filters)
    ranked_tables = sorted(rrf_scores.items(), key=lambda item: item[1], reverse=True)
    min_keep_score = max(0.025, top_score * 0.15) if len(ranked_tables) >= 2 and top_score >= 0.15 else 0.0
    selected_names: list[str] = []
    for tname, sc in ranked_tables:
        if len(selected_names) >= 2 and sc < min_keep_score:
            break
        covering_views = [
            v for v in cache.base_to_views.get(tname, [])
            if (allowed_scope is None or v in allowed_scope)
            and (
                not clinic_explicit
                or any(c.column_name.lower() == "clinic_name" for c in cache.tables[v].columns)
            )
        ]
        if covering_views:
            for cv in covering_views:
                if cv not in selected_names:
                    selected_names.append(cv)
                    rrf_scores[cv] = max(rrf_scores.get(cv, 0.0), rrf_scores.get(tname, 0.0))
            continue
        if tname not in selected_names:
            selected_names.append(tname)
        if len(selected_names) >= limit:
            break
    if not selected_names:
        selected_names = [name for name, _ in ranked_tables[:limit]]

    # Keep graph expansion inside the same scope as the ranked candidates.
    eligible = {
        name for name, table in cache.tables.items()
        if table.kind != "security" and (allowed_scope is None or name in allowed_scope)
    }
    view_names = {name for name, table in cache.tables.items() if table.kind == "view"}
    root = cache.patient_root
    if root in eligible and any(
        fk.src_table in selected_names and fk.dst_table == root for fk in cache.fks
    ):
        selected_names = [root, *selected_names]

    top_facts = {
        name for name in selected_names[:6]
        if cache.tables[name].kind == "table"
        and (cache.tables[name].row_count is None or cache.tables[name].row_count > 0)
    }
    # Reserve some room for labels of the highest-ranked fact tables.
    master_cap = min(4 if limit <= 10 else 8, max(0, limit - 2))
    masters = list(dict.fromkeys(
        fk.dst_table for fk in cache.fks
        if fk.src_table in top_facts
        and fk.src_column.lower() not in METADATA_FK_COLUMNS
        and fk.dst_table in eligible
        and cache.tables[fk.dst_table].kind in ("lookup", "master")
        and fk.dst_table not in selected_names
    ))[:master_cap]
    leading = max(2, limit - len(masters))
    final_names, join_instructions, join_sql_clauses = select_join_context(
        selected_names[:leading] + masters + selected_names[leading:],
        cache.fks,
        allowed_tables=eligible - covered_by_views(selected_names, cache.view_sources, root),
        patient_root=root,
        view_names=view_names,
        limit=limit,
        catalog=cache.tables,
        base_to_views=cache.base_to_views,
        single_clinic=bool(clinic_explicit),
    )

    retrieved = [
        RetrievedTable(
            table=cache.tables[n],
            score=rrf_scores.get(n, 0.01),
            evidence=evidence.get(n, ["fk_bridge"]),
        )
        for n in final_names
        if n in cache.tables
    ]

    # Ranking evidence, expressed as a saturating score rather than a calibrated probability.
    confidence = top_score / (top_score + 0.25)
    latency_ms = int((time.perf_counter() - t0) * 1000)
    logger.info(
        "[STAGE:retrieval] tables=%s top_scores=%s examples=%d confidence=%.3f latency_ms=%d",
        [rt.table.table_name for rt in retrieved],
        [(rt.table.table_name, round(rt.score, 4), rt.evidence[:2]) for rt in retrieved[:5]],
        len(scored_examples),
        confidence,
        latency_ms,
    )
    return RetrievalResult(
        tables=retrieved,
        join_instructions=join_instructions,
        join_sql_clauses=join_sql_clauses,
        examples=[example for example in scored_examples if set(example.tables).issubset(final_names)][:2],
        confidence=confidence,
        needs_clarification=False,
        latency_ms=latency_ms,
        vector_disabled=vector_disabled,
    )


async def fetch_top_golden_examples(
    query_embedding: list[float] | None,
    limit: int = 3,
) -> list[CatalogExample]:
    """Fetch top-N semantically closest verified golden (question, sql) pairs using pgvector or numpy cosine similarity."""
    if not query_embedding:
        return []
    pool = await get_pool()
    async with pool.acquire() as conn:
        try:
            has_vec = bool(await conn.fetchval("SELECT EXISTS (SELECT 1 FROM pg_type WHERE typname = 'vector');"))
            if has_vec:
                vec_lit = "[" + ",".join(f"{float(x):.6f}" for x in query_embedding) + "]"
                rows = await conn.fetch(
                    """
                    SELECT question, sql, tables, (1.0 - (embedding <=> $1::vector)) AS sim
                    FROM chatbot.catalog_examples
                    WHERE verified = TRUE AND (COALESCE(source, '') NOT LIKE 'feedback_verified%' OR source = 'feedback_verified:' || (SELECT value FROM chatbot.catalog_meta WHERE key = 'catalog_version')) AND embedding IS NOT NULL
                    ORDER BY embedding <=> $1::vector
                    LIMIT $2;
                    """,
                    vec_lit,
                    limit,
                )
                examples = [
                    CatalogExample(
                        question=r["question"],
                        sql=r["sql"],
                        tables=list(r["tables"] or []),
                        score=float(r["sim"] or 0.0),
                    )
                    for r in rows
                ]
                logger.info(
                    "[STAGE:few_shot] count=%d top=%s",
                    len(examples),
                    [(e.question[:60], round(e.score, 3)) for e in examples],
                )
                return examples
        except Exception:
            pass

        rows = await conn.fetch(
            "SELECT question, sql, tables, embedding FROM chatbot.catalog_examples WHERE verified = TRUE AND (COALESCE(source, '') NOT LIKE 'feedback_verified%' OR source = 'feedback_verified:' || (SELECT value FROM chatbot.catalog_meta WHERE key = 'catalog_version')) AND embedding IS NOT NULL;"
        )
    if not rows:
        return []
    import json as _json
    qv = np.array(query_embedding, dtype=np.float32)
    qn = float(np.linalg.norm(qv))
    if qn <= 0:
        return []
    qv = qv / qn
    scored: list[tuple[float, Any]] = []
    for r in rows:
        raw_emb = r["embedding"]
        vec = list(raw_emb) if not isinstance(raw_emb, str) else _json.loads(raw_emb)
        if not vec:
            continue
        ev = np.array(vec, dtype=np.float32)
        en = float(np.linalg.norm(ev))
        if en > 0:
            sim = float(np.dot(ev / en, qv))
            scored.append((sim, r))
    scored.sort(key=lambda x: x[0], reverse=True)
    return [
        CatalogExample(
            question=r["question"],
            sql=r["sql"],
            tables=list(r["tables"] or []),
            score=sim,
        )
        for sim, r in scored[:limit]
    ]


@dataclass(frozen=True)
class RetrievalRequest:
    question: str
    sections: list[QuerySection]
    eligible_catalog: dict[str, CatalogTable]
    view_sources: dict[str, set[str]]
    clinic: str | None = None


async def ground(
    request: RetrievalRequest,
    search: Callable[[str], Awaitable[RetrievalResult]],
    *,
    previous: RetrievalResult | None = None,
    missing: tuple[str, ...] = (),
) -> tuple[RetrievalResult, Coverage]:
    focused = request.question
    if previous is not None:
        focused = " ".join(missing) or " ".join(
            section.entity + " " + " ".join(section.requested_fields)
            for section in request.sections
        ) or focused
    selected = await search(focused)
    if previous is not None:
        merged = {entry.table.table_name: entry for entry in previous.tables}
        for entry in selected.tables:
            merged.setdefault(entry.table.table_name, entry)
        selected = previous.model_copy(update={"tables": list(merged.values())})
    return cover_query_sections(
        selected, request.sections, request.eligible_catalog, request.view_sources, clinic=request.clinic,
    )


def context_route(*, missing: tuple[str, ...], expansions: int, limit: int, ambiguous: bool) -> str:
    if missing and expansions < limit:
        return "expand"
    if ambiguous:
        return "clarify"
    return "uncovered" if missing else "continue"
