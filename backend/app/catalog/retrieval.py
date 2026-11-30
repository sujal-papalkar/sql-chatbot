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
import logging
import re
import time
from typing import Any

import numpy as np

from app.catalog.joins import resolve_joins_from_fks
from app.catalog.models import (
    CatalogColumn,
    CatalogExample,
    CatalogFK,
    CatalogTable,
    RetrievalResult,
    RetrievedTable,
)
from app.catalog.value_index import search_values
from app.core.config import settings
from app.core.db import get_pool
from app.llm.schemas import CarriedFilters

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
                   reviewed, business_rules, display_columns, is_active_col, twin_group, embedding
            FROM chatbot.catalog_tables;
            """
        )
        c_rows = await conn.fetch(
            """
            SELECT table_name, column_name, data_type, role, is_pk, is_fk, is_array,
                   is_sensitive, description, allowed_values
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
            "SELECT question, sql, tables FROM chatbot.catalog_examples WHERE verified = TRUE;"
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
        # Only clinical fact tables (kind == 'table') are considered covered by a view
        if bt in tables and tables[bt].kind == "table":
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


def get_scoped_tables(cache: _CatalogCache) -> set[str] | None:
    raw = (getattr(settings, "catalog_scope_patterns", "") or "").strip()
    if not raw:
        return None
    patterns = [p.strip().lower() for p in raw.split(",") if p.strip()]
    if not patterns:
        return None
    non_sec = {t for t, ct in cache.tables.items() if ct.kind != "security"}
    core = {t for t in non_sec if any(fnmatch.fnmatch(t.lower(), pat) for pat in patterns)}
    joins = {fk.dst_table for fk in cache.fks if fk.src_table in core} & non_sec
    return core | joins


async def retrieve_schema(
    standalone_question: str,
    carried_filters: CarriedFilters | None = None,
    query_embedding: list[float] | None = None,
    max_tables: int | None = None,
    raw_question: str | None = None,
    extra_evidence_tables: list[str] | None = None,
) -> RetrievalResult:
    t0 = time.perf_counter()
    cache = await _ensure_cache_loaded()
    allowed_scope = get_scoped_tables(cache)
    limit = min(max_tables or 20, 20)
    # Reuse the pre-computed emb_name_set; rebuild only if stress-test has extended emb_names
    emb_name_set = cache.emb_name_set if len(cache.emb_name_set) == len(cache.emb_names) else set(cache.emb_names)
    if query_embedding is None and cache.emb_matrix is not None and (settings.openai_api_key or "").strip():
        try:
            import asyncio
            from app.llm.client import llm_client
            query_embedding = await asyncio.wait_for(
                llm_client.embed_text_cached(standalone_question), timeout=2.5
            )
        except Exception:
            query_embedding = None
    combined_q = f"{standalone_question} {raw_question or ''}".strip()
    q_clean = re.sub(r"<[A-Z_]+_\d+>", " ", combined_q.lower())
    q_words = set(re.findall(r"[a-z0-9_]+", q_clean))
    q_stems = {w.rstrip("s") for w in q_words if len(w) > 3} | q_words
    q_content_stems = {w for w in q_stems if w not in _RETRIEVAL_STOPWORDS}
    if not q_content_stems:
        q_content_stems = q_stems
    record_scope = detect_record_scope(combined_q)

    rrf_scores: dict[str, float] = {}
    evidence: dict[str, list[str]] = {}

    def _add_score(tbl: str, pts: float, ev: str) -> None:
        if tbl not in cache.tables or cache.tables[tbl].kind == "security":
            return
        if allowed_scope is not None and tbl not in allowed_scope:
            return
        rrf_scores[tbl] = rrf_scores.get(tbl, 0.0) + pts
        evidence.setdefault(tbl, []).append(ev)

    for et in (extra_evidence_tables or []):
        t_base = et.split(".")[-1].lower()
        _add_score(t_base, 0.25, "linked_entity")
        for fk in cache.fks:
            if fk.dst_table == t_base:
                _add_score(fk.src_table, 0.15, f"linked_fk:{t_base}")

    # 1. Synonyms (exact + stemmed)
    for w in q_stems:
        for tbl, weight in cache.synonyms.get(w, []):
            _add_score(tbl, 0.05 * weight, f"synonym:{w}")

    # 2 & 3b. Value index (trigram) + PostgreSQL Full-Text Search (tsvector) in parallel
    import asyncio

    async def _fetch_val_matches():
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

    val_matches, fts_rows = await asyncio.gather(_fetch_val_matches(), _fetch_fts_matches())
    for vm in val_matches:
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

    # 5. Example similarity
    scored_examples: list[CatalogExample] = []
    for ex in cache.examples:
        ew = set(re.findall(r"[a-z0-9]+", ex.question.lower()))
        ov = len(q_stems & ew)
        if ov >= 2:
            sc = ov / max(1, len(ew))
            scored_examples.append(CatalogExample(question=ex.question, sql=ex.sql, tables=ex.tables, score=sc))
            for et in ex.tables:
                _add_score(et, 0.03 * sc, "example")
    scored_examples.sort(key=lambda e: e.score, reverse=True)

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
        )

    # 6. View lineage replacement (B5): replace covered base tables with their unified view
    #    when no clinic is explicit, OR when the covering view itself exposes `clinic_name`.
    clinic_explicit = detect_explicit_scope(q_clean, cache, carried_filters)
    ranked_tables = sorted(rrf_scores.items(), key=lambda x: x[1], reverse=True)
    selected_names: list[str] = []
    for tname, _ in ranked_tables:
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
        selected_names = [t for t, _ in ranked_tables[:limit]]

    # 7. FK graph expansion (bridge + master lookup tables)
    expanded, join_instructions, join_sql_clauses = resolve_joins_from_fks(
        selected_names, cache.fks, patient_root=cache.patient_root
    )
    final_names: list[str] = []
    for n in list(dict.fromkeys(selected_names + sorted(expanded))):
        if not clinic_explicit and n in cache.base_to_views:
            for cv in cache.base_to_views[n]:
                if (allowed_scope is None or cv in allowed_scope) and cv not in final_names:
                    final_names.append(cv)
            continue
        if n not in final_names:
            final_names.append(n)
    # Ensure patient_root is included within top `limit` whenever any retrieved table/view has a FK to it
    if cache.patient_root in cache.tables and cache.patient_root not in final_names[:limit]:
        has_pat_fk = cache.patient_root in final_names or any(
            fk.src_table in final_names[:limit] and fk.dst_table == cache.patient_root
            for fk in cache.fks
        )
        if has_pat_fk:
            final_names = [cache.patient_root] + [n for n in final_names if n != cache.patient_root]
    final_names = final_names[:limit]

    # 7b. Replace low-scoring tail tables with FK master/lookup tables for the top clinical fact table
    #     (keeping total retrieved tables <= limit).
    from app.catalog.joins import METADATA_FK_COLUMNS
    top_fact_tables = [
        n for n in final_names[:3]
        if n in cache.tables and cache.tables[n].kind == "table" and n not in cache.base_to_views
    ][:1]
    added_masters: list[str] = []
    for ft in top_fact_tables:
        for fk in cache.fks:
            if fk.src_table == ft and fk.src_column.lower() not in METADATA_FK_COLUMNS:
                dst = fk.dst_table
                if (
                    dst in cache.tables
                    and cache.tables[dst].kind in ("lookup", "master")
                    and dst not in final_names
                    and dst not in added_masters
                    and (allowed_scope is None or dst in allowed_scope)
                ):
                    added_masters.append(dst)
                    if len(added_masters) >= 4:
                        break

    if added_masters:
        keep_count = max(2, limit - len(added_masters))
        core_keep = final_names[:keep_count]
        final_names = (core_keep + added_masters)[:limit]
        _, join_instructions, join_sql_clauses = resolve_joins_from_fks(
            final_names, cache.fks, patient_root=cache.patient_root
        )
    else:
        # Ensure patient_root is included within top `limit` whenever any retrieved table/view has a FK to it
        pass

    retrieved = [
        RetrievedTable(
            table=cache.tables[n],
            score=rrf_scores.get(n, 0.01),
            evidence=evidence.get(n, ["fk_bridge"]),
        )
        for n in final_names
        if n in cache.tables
    ]

    confidence = min(1.0, top_score * 8.0)
    return RetrievalResult(
        tables=retrieved,
        join_instructions=join_instructions,
        join_sql_clauses=join_sql_clauses,
        examples=scored_examples[:5],
        confidence=confidence,
        needs_clarification=False,
        latency_ms=int((time.perf_counter() - t0) * 1000),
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
                    WHERE verified = TRUE AND embedding IS NOT NULL
                    ORDER BY embedding <=> $1::vector
                    LIMIT $2;
                    """,
                    vec_lit,
                    limit,
                )
                return [
                    CatalogExample(
                        question=r["question"],
                        sql=r["sql"],
                        tables=list(r["tables"] or []),
                        score=float(r["sim"] or 0.0),
                    )
                    for r in rows
                ]
        except Exception:
            pass

        rows = await conn.fetch(
            "SELECT question, sql, tables, embedding FROM chatbot.catalog_examples WHERE verified = TRUE AND embedding IS NOT NULL;"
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
