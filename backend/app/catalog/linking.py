"""
Unified Term Index & Typed-by-Match Linking (B1, B2, B3).
- Searches ALL sources (values, tables, columns, allowed_values, synonyms, learned terms)
  in a single UNION ALL query regardless of LLM span kind.
- Scores contiguous 1..3-gram sub-spans using catalog-derived IDF weights, pg_trgm,
  Snowball stemmer, and optional embeddings (weights in Settings).
- Fails open before SQL (returns resolved / ambiguous / unresolved without blocking SQL).
"""
from __future__ import annotations

import asyncio
import calendar
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Literal

import snowballstemmer

from app.catalog.vocab import get_idf_weights
from app.catalog.models import is_narrative_field
from app.core.config import settings
from app.core.db import get_pool
from app.llm.client import llm_client
from app.llm.schemas import SpanItem

logger = logging.getLogger("sql_chatbot.catalog.linking")
_STEMMER = snowballstemmer.stemmer("english")
_MONTH_WORDS = {m.lower() for m in list(calendar.month_name)[1:] + list(calendar.month_abbr)[1:] if m}
_LINK_TOKEN_ALIASES: dict[str, str] = {
    "fu": "follow up",
    "followup": "follow up",
    "follow-up": "follow up",
}
_last_vec_warn_ts: float = 0.0
_pgvector_ready: bool | None = None


async def _is_pgvector_ready(conn) -> bool:
    global _pgvector_ready
    if _pgvector_ready is not None:
        return _pgvector_ready
    try:
        has_type = await conn.fetchval("SELECT EXISTS (SELECT 1 FROM pg_type WHERE typname = 'vector');")
        if not isinstance(has_type, bool):
            return True
        if not has_type:
            _pgvector_ready = False
            return False
        has_rows = await conn.fetchval(
            """
            SELECT EXISTS (SELECT 1 FROM chatbot.catalog_values WHERE embedding IS NOT NULL LIMIT 1)
                OR EXISTS (SELECT 1 FROM chatbot.catalog_tables WHERE embedding IS NOT NULL LIMIT 1)
                OR EXISTS (SELECT 1 FROM chatbot.catalog_columns WHERE embedding IS NOT NULL LIMIT 1);
            """
        )
        if not isinstance(has_rows, bool):
            return True
        _pgvector_ready = bool(has_rows)
    except Exception:
        _pgvector_ready = False
    return _pgvector_ready


def _warn_vector_disabled_once_per_min(reason: str) -> None:
    global _last_vec_warn_ts
    now = time.monotonic()
    if now - _last_vec_warn_ts >= 60.0:
        _last_vec_warn_ts = now
        logger.warning("Vector scoring disabled in unified_search: %s", reason)


@dataclass
class LinkCandidate:
    value: str
    normalized_value: str
    target_table: str
    target_column: str
    entity_type: str
    source_type: Literal["value", "table", "column", "synonym", "learned"]
    score: float
    matched_ngram: str = ""
    score_breakdown: dict[str, float] = field(default_factory=dict)


@dataclass
class LinkedEntity:
    raw: str
    matched_ngram: str
    resolved_value: str
    target_table: str
    target_column: str
    entity_type: str
    source_type: str
    score: float


@dataclass
class LinkingOutcome:
    status: Literal["resolved", "ambiguous", "unresolved", "ok"]
    resolved_values: list[LinkedEntity] = field(default_factory=list)
    schema_concepts: list[LinkedEntity] = field(default_factory=list)
    unresolved_terms: list[tuple[str, list[LinkCandidate]]] = field(default_factory=list)
    group_terms: list[tuple[str, list[LinkCandidate]]] = field(default_factory=list)
    ask_raw: str = ""
    ask_options: list[LinkCandidate] = field(default_factory=list)
    schema_evidence_tables: list[str] = field(default_factory=list)
    trace: list[dict[str, Any]] = field(default_factory=list)
    vector_disabled: bool = False

    @property
    def linked(self) -> list[LinkedEntity]:
        return self.resolved_values


def _stem_tokens(text: str) -> list[str]:
    words = re.findall(r"[a-z0-9]+", (text or "").lower())
    return [_STEMMER.stemWord(w) for w in words if len(w) >= 2]


def _generate_ngrams(text: str, idf: dict[str, float]) -> list[tuple[str, float]]:
    """Generates contiguous 1..3-gram sub-spans weighted by catalog IDF."""
    words = re.findall(r"[a-z0-9]+", (text or "").lower())
    if not words:
        return []
    seen: set[str] = set()
    grams: list[tuple[str, float]] = []
    for n in (3, 2, 1):
        for i in range(len(words) - n + 1):
            sub = words[i : i + n]
            phrase = " ".join(sub)
            if phrase in seen:
                continue
            seen.add(phrase)
            # Information weight = average IDF of tokens in the n-gram (normalized ~0..1)
            weights = [idf.get(w, 2.5) for w in sub]
            max_w = max(weights)
            avg_w = sum(weights) / len(weights)
            # Penalize multi-word phrases that dilute an informative token with low-IDF filler
            info_factor = min(1.0, avg_w / max(max_w, 1e-6) + 0.15) if n > 1 else 1.0
            grams.append((phrase, info_factor))
    return grams


async def unified_search(
    query_phrase: str,
    limit: int = 8,
    *,
    query_embedding: list[float] | None = None,
    vector_status: dict[str, bool] | None = None,
) -> list[LinkCandidate]:
    """Single UNION ALL query across learned_terms, catalog_values, catalog_tables, catalog_columns, and catalog_synonyms, fused with pgvector similarity."""
    q = (query_phrase or "").strip().lower()
    if len(q) < 2:
        return []

    pool = await get_pool()
    vec_rows: list[Any] = []
    q_emb_vec: list[float] | None = query_embedding
    async with pool.acquire() as conn:
        pgvec_ok = await _is_pgvector_ready(conn)
        vector_disabled = False
        vec_literal: str | None = None
        if not (settings.openai_api_key or "").strip() and q_emb_vec is None:
            vector_disabled = True
            _warn_vector_disabled_once_per_min("missing OPENAI_API_KEY")
        else:
            if q_emb_vec is None:
                try:
                    q_emb_vec = await asyncio.wait_for(llm_client.embed_text_cached(q), timeout=2.5)
                except Exception as exc:
                    vector_disabled = True
                    _warn_vector_disabled_once_per_min(f"embedding API error: {exc}")
            if q_emb_vec is not None and pgvec_ok:
                vec_literal = "[" + ",".join(f"{float(x):.6f}" for x in q_emb_vec) + "]"
        rows = await conn.fetch(
            """
            SELECT source_type, entity_type, val, norm_val, target_table, target_column, trgm_sim
            FROM (
                SELECT 'learned'::text AS source_type,
                       resolved_type AS entity_type,
                       resolved_value AS val,
                       lower(resolved_value) AS norm_val,
                       target_table,
                       target_column,
                       CASE WHEN lower(raw_term) = $1 THEN 1.0
                            ELSE similarity(lower(raw_term), $1) END AS trgm_sim
                FROM chatbot.catalog_learned_terms
                WHERE status = 'approved'
                  AND (lower(raw_term) = $1 OR lower(raw_term) % $1)

                UNION ALL

                SELECT 'value'::text AS source_type,
                       entity_type,
                       value AS val,
                       normalized_value AS norm_val,
                       target_table,
                       target_column,
                       CASE WHEN replace(normalized_value, '-', ' ') = replace($1, '-', ' ') THEN 1.0
                            ELSE (0.30 * similarity(replace(normalized_value, '-', ' '), replace($1, '-', ' ')) + 0.70 * word_similarity(replace($1, '-', ' '), replace(normalized_value, '-', ' ')))
                       END AS trgm_sim
                FROM chatbot.catalog_values
                WHERE replace(normalized_value, '-', ' ') % replace($1, '-', ' ')
                   OR replace($1, '-', ' ') <% replace(normalized_value, '-', ' ')
                   OR (replace(normalized_value, '-', ' ') LIKE '%' || replace($1, '-', ' ') || '%' AND length($1) >= 4)

                UNION ALL

                SELECT 'table'::text AS source_type,
                       domain AS entity_type,
                       table_name AS val,
                       lower(replace(table_name, '_', ' ')) AS norm_val,
                       table_name AS target_table,
                       ''::text AS target_column,
                       GREATEST(
                           similarity(replace(table_name, '_', ' '), $1),
                           word_similarity($1, replace(table_name, '_', ' ')),
                           word_similarity($1, lower(description))
                       ) AS trgm_sim
                FROM chatbot.catalog_tables
                WHERE kind != 'security'
                  AND (
                      replace(table_name, '_', ' ') % $1
                      OR $1 <% replace(table_name, '_', ' ')
                      OR $1 <% lower(description)
                  )

                UNION ALL

                SELECT 'column'::text AS source_type,
                       role AS entity_type,
                       column_name AS val,
                       lower(replace(column_name, '_', ' ')) AS norm_val,
                       table_name AS target_table,
                       column_name AS target_column,
                       GREATEST(
                           similarity(replace(column_name, '_', ' '), $1),
                           word_similarity($1, replace(column_name, '_', ' '))
                       ) AS trgm_sim
                FROM chatbot.catalog_columns
                WHERE NOT is_sensitive
                  AND (
                      replace(column_name, '_', ' ') % $1
                      OR $1 <% replace(column_name, '_', ' ')
                  )

                UNION ALL

                SELECT 'synonym'::text AS source_type,
                       'synonym'::text AS entity_type,
                       keyword AS val,
                       lower(keyword) AS norm_val,
                       target_table,
                       COALESCE(target_column, '') AS target_column,
                       CASE WHEN lower(keyword) = $1 THEN 0.80
                            ELSE 0.80 * similarity(lower(keyword), $1) END AS trgm_sim
                FROM chatbot.catalog_synonyms
                WHERE lower(keyword) = $1 OR lower(keyword) % $1
            ) u
            WHERE trgm_sim >= 0.25
            ORDER BY trgm_sim DESC
            LIMIT $2;
            """,
            q,
            limit * 3,
        )
        if not vector_disabled and vec_literal:
            try:
                vec_rows = await conn.fetch(
                    """
                    SELECT source_type, entity_type, val, norm_val, target_table, target_column, vec_sim
                    FROM (
                        (
                            SELECT 'value'::text AS source_type,
                                   entity_type,
                                   value AS val,
                                   normalized_value AS norm_val,
                                   target_table,
                                   target_column,
                                   GREATEST(0.0, 1.0 - (embedding <=> $1::vector)) AS vec_sim
                            FROM chatbot.catalog_values
                            WHERE embedding IS NOT NULL
                            ORDER BY embedding <=> $1::vector
                            LIMIT GREATEST($2, 15)
                        )
                        UNION ALL
                        (
                            SELECT 'value'::text AS source_type,
                                   entity_type,
                                   value AS val,
                                   normalized_value AS norm_val,
                                   target_table,
                                   target_column,
                                   GREATEST(0.0, 1.0 - (embedding <=> $1::vector)) AS vec_sim
                            FROM chatbot.catalog_values
                            WHERE embedding IS NOT NULL AND target_table LIKE 'v_%'
                            ORDER BY embedding <=> $1::vector
                            LIMIT 8
                        )
                        UNION ALL
                        (
                            SELECT 'table'::text AS source_type,
                                   domain AS entity_type,
                                   table_name AS val,
                                   lower(replace(table_name, '_', ' ')) AS norm_val,
                                   table_name AS target_table,
                                   ''::text AS target_column,
                                   GREATEST(0.0, 1.0 - (embedding <=> $1::vector)) AS vec_sim
                            FROM chatbot.catalog_tables
                            WHERE kind != 'security' AND embedding IS NOT NULL
                            ORDER BY embedding <=> $1::vector
                            LIMIT $2
                        )
                        UNION ALL
                        (
                            SELECT 'column'::text AS source_type,
                                   role AS entity_type,
                                   column_name AS val,
                                   lower(replace(column_name, '_', ' ')) AS norm_val,
                                   table_name AS target_table,
                                   column_name AS target_column,
                                   GREATEST(0.0, 1.0 - (embedding <=> $1::vector)) AS vec_sim
                            FROM chatbot.catalog_columns
                            WHERE NOT is_sensitive AND embedding IS NOT NULL
                            ORDER BY embedding <=> $1::vector
                            LIMIT $2
                        )
                    ) v
                    ORDER BY vec_sim DESC
                    LIMIT $2;
                    """,
                    vec_literal,
                    limit * 3,
                )
                if not vec_rows:
                    vector_disabled = True
                    _warn_vector_disabled_once_per_min("catalog vector columns are not populated")
            except Exception as exc:
                vector_disabled = True
                _warn_vector_disabled_once_per_min(f"pgvector query failed: {exc}")

    if vector_status is not None and vector_disabled:
        vector_status["disabled"] = True

    q_stems = set(_stem_tokens(q))
    from app.catalog.retrieval import _ensure_cache_loaded, get_scoped_tables
    cache = await _ensure_cache_loaded()
    allowed_scope = get_scoped_tables(cache)

    # Fallback to numpy cosine similarity over catalog_tables embeddings when pgvector is unavailable
    if not vec_rows and not vector_disabled and q_emb_vec is not None and getattr(cache, "emb_matrix", None) is not None:
        import numpy as np
        qv = np.array(q_emb_vec, dtype=np.float32)
        qn = float(np.linalg.norm(qv))
        if qn > 0:
            sims = cache.emb_matrix @ (qv / qn)
            top_idx = np.argsort(-sims)[: limit * 2]
            for idx in top_idx:
                sc = float(sims[idx])
                if sc > 0.25:
                    tn = cache.emb_names[idx]
                    ct = cache.tables.get(tn)
                    vec_rows.append(
                        {
                            "source_type": "table",
                            "entity_type": ct.domain if ct else "general",
                            "val": tn,
                            "norm_val": tn.replace("_", " "),
                            "target_table": tn,
                            "target_column": "",
                            "vec_sim": sc,
                        }
                    )

    merged: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    for r in rows:
        key = (r["source_type"], r["target_table"] or "", r["target_column"] or "", r["norm_val"] or "")
        merged[key] = {
            "source_type": r["source_type"],
            "entity_type": r["entity_type"],
            "val": r["val"],
            "norm_val": r["norm_val"],
            "target_table": r["target_table"],
            "target_column": r["target_column"],
            "trgm_sim": float(r["trgm_sim"]),
            "vec_sim": 0.0,
        }
    for vr in vec_rows:
        key = (vr["source_type"], vr["target_table"] or "", vr["target_column"] or "", vr["norm_val"] or "")
        if key in merged:
            merged[key]["vec_sim"] = max(merged[key]["vec_sim"], float(vr["vec_sim"]))
        else:
            merged[key] = {
                "source_type": vr["source_type"],
                "entity_type": vr["entity_type"],
                "val": vr["val"],
                "norm_val": vr["norm_val"],
                "target_table": vr["target_table"],
                "target_column": vr["target_column"],
                "trgm_sim": 0.0,
                "vec_sim": float(vr["vec_sim"]),
            }

    scored: list[LinkCandidate] = []
    for r in merged.values():
        if r["source_type"] in {"value", "learned"} and is_narrative_field(r["target_column"] or ""):
            continue
        if allowed_scope is not None and r["source_type"] == "value":
            t_base = (r["target_table"] or "").split(".")[-1].lower()
            if t_base and t_base not in allowed_scope:
                continue
        trgm_s = float(r["trgm_sim"])
        cand_stems = set(_stem_tokens(r["norm_val"]))
        stem_s = (len(q_stems & cand_stems) / len(q_stems)) if (q_stems and cand_stems) else 0.0
        if stem_s >= 1.0 and r["source_type"] in ("value", "learned", "synonym"):
            stem_s = 1.0
        vec_s = float(r["vec_sim"]) if not vector_disabled else 0.0
        if r["source_type"] == "learned" and trgm_s >= 0.85:
            stem_s = max(stem_s, trgm_s)
            vec_s = max(vec_s, trgm_s)

        if not vector_disabled:
            w_sum = settings.link_weight_trgm + settings.link_weight_stem + settings.link_weight_vec
            fused = (
                settings.link_weight_trgm * trgm_s
                + settings.link_weight_stem * stem_s
                + settings.link_weight_vec * vec_s
            )
            if w_sum > 0:
                fused = fused / w_sum
        else:
            w_sum = settings.link_weight_trgm + settings.link_weight_stem
            fused = (settings.link_weight_trgm * trgm_s + settings.link_weight_stem * stem_s)
            if w_sum > 0:
                fused = fused / w_sum

        target = (r["target_table"] or "").split(".")[-1].lower()
        metadata = cache.tables.get(target)
        if r["source_type"] == "value" and metadata and metadata.kind in {"master", "lookup"}:
            fused = min(1.0, fused + 0.05)

        scored.append(
            LinkCandidate(
                value=r["val"],
                normalized_value=r["norm_val"],
                target_table=r["target_table"],
                target_column=r["target_column"],
                entity_type=r["entity_type"],
                source_type=r["source_type"],
                score=round(min(1.0, fused), 4),
                matched_ngram=q,
                score_breakdown={
                    "trgm": round(trgm_s, 3),
                    "stem": round(stem_s, 3),
                    "vec": round(vec_s, 3) if not vector_disabled else 0.0,
                },
            )
        )

    scored.sort(key=lambda c: c.score, reverse=True)
    return scored[:limit]


async def _find_value_candidates(
    raw_text: str,
    norm_text: str,
    value_type_hint: str | None = None,
    limit: int = 6,
) -> list[LinkCandidate]:
    """Compatibility helper used by verifier.py A7."""
    cands = await unified_search(norm_text or raw_text, limit=limit)
    return [c for c in cands if c.source_type in ("value", "learned")]


async def link_spans(
    *,
    spans: list[SpanItem],
    unknown_or_near_tokens: list[str] | None = None,
    catalog_version: str = "",
) -> LinkingOutcome:
    """
    Unified typed-by-match linking (B1-B3).
    Never uses spans[].kind to restrict which sources are searched.
    Never blocks SQL on unresolved terms.
    """
    idf = await get_idf_weights(catalog_version)
    resolved_values: list[LinkedEntity] = []
    schema_concepts: list[LinkedEntity] = []
    unresolved_terms: list[tuple[str, list[LinkCandidate]]] = []
    group_terms: list[tuple[str, list[LinkCandidate]]] = []
    schema_evidence: list[str] = []
    trace: list[dict[str, Any]] = []
    vector_status: dict[str, bool] = {"disabled": False}

    raw_items: list[tuple[str, str, bool]] = []
    for sp in spans:
        r = (sp.raw or "").strip()
        n = (sp.normalized or r).strip()
        if not r or (r.startswith("<") and r.endswith(">")) or sp.kind == "filler":
            continue
        if n.lower() in _MONTH_WORDS or r.lower() in _MONTH_WORDS or n.isdigit():
            continue
        raw_items.append((r, n, sp.match_scope == "group"))

    if not raw_items and unknown_or_near_tokens:
        for tok in unknown_or_near_tokens:
            if len(tok) >= 3 and not (tok.startswith("<") and tok.endswith(">")):
                raw_items.append((tok, tok, False))

    for raw_phrase, norm_phrase, group_scope in raw_items:
        # Score 1..3-gram sub-spans across BOTH raw and normalized forms (plus token aliases like fu -> follow up)
        alias_norm = _LINK_TOKEN_ALIASES.get(norm_phrase.lower()) or _LINK_TOKEN_ALIASES.get(raw_phrase.lower())
        ngrams = _generate_ngrams(alias_norm or norm_phrase, idf)
        if raw_phrase.lower() != norm_phrase.lower():
            ngrams.extend(_generate_ngrams(raw_phrase, idf))

        # Keep only informative n-grams (filter out single generic low-IDF tokens if better n-grams exist)
        best_cands: list[LinkCandidate] = []
        best_score = -1.0
        best_ngram = norm_phrase
        group_candidates: dict[tuple[str, str, str], LinkCandidate] = {}

        for ng, info_factor in ngrams[:10]:
            cands = await unified_search(ng, limit=10, vector_status=vector_status)
            if not cands:
                continue
            if group_scope:
                for candidate in cands:
                    if candidate.source_type not in ("value", "learned"):
                        continue
                    key = (candidate.target_table, candidate.target_column, candidate.value.casefold())
                    previous = group_candidates.get(key)
                    if previous is None or candidate.score > previous.score:
                        group_candidates[key] = candidate
            adj_top = cands[0].score * info_factor
            if adj_top > best_score:
                best_score = adj_top
                best_ngram = ng
                best_cands = cands

        trace.append(
            {
                "raw": raw_phrase,
                "normalized": norm_phrase,
                "best_ngram": best_ngram,
                "top_candidates": [
                    {
                        "source_type": c.source_type,
                        "value": c.value,
                        "target": f"{c.target_table}.{c.target_column}".strip("."),
                        "score": c.score,
                        "breakdown": c.score_breakdown,
                    }
                    for c in best_cands[:3]
                ],
            }
        )

        if group_scope:
            # Related labels are evidence for locating the group, not an exhaustive set of members.
            candidates = sorted(group_candidates.values(), key=lambda c: c.score, reverse=True)[:8]
            group_terms.append((norm_phrase, candidates))
            for candidate in [*candidates, *best_cands[:2]]:
                if candidate.target_table and candidate.target_table not in schema_evidence:
                    schema_evidence.append(candidate.target_table)
            continue

        if not best_cands:
            unresolved_terms.append((raw_phrase, []))
            continue

        top = best_cands[0]
        # Fix 3: If user term/stem is a prefix of 2+ distinct values in the top value family
        # (e.g. "diabetes" -> "Type 2 Diabetes Mellitus", "Gestational Diabetes"), resolve as ILIKE '%stem%'
        if top.source_type in ("value", "learned"):
            stems = _stem_tokens(best_ngram)
            stem_tok = stems[0] if stems else best_ngram.lower()
            if len(stem_tok) >= 4:
                same_fam_vals = {
                    c.value.strip().lower(): c
                    for c in best_cands
                    if c.source_type in ("value", "learned")
                    and c.target_table == top.target_table
                    and c.target_column == top.target_column
                    and any(
                        w.startswith(stem_tok) or w.startswith(best_ngram.lower())
                        for w in re.findall(r"[a-z0-9]+", c.normalized_value.lower())
                    )
                }
                if len(same_fam_vals) >= 2:
                    resolved_values.append(
                        LinkedEntity(
                            raw=raw_phrase,
                            matched_ngram=best_ngram,
                            resolved_value=f"ILIKE '%{stem_tok}%'",
                            target_table=top.target_table,
                            target_column=top.target_column,
                            entity_type=top.entity_type,
                            source_type=top.source_type,
                            score=top.score,
                        )
                    )
                    if top.target_table and top.target_table not in schema_evidence:
                        schema_evidence.append(top.target_table)
                    continue

        same_kind_cands = [
            c for c in best_cands[1:]
            if (c.source_type in ("value", "learned")) == (top.source_type in ("value", "learned"))
            and c.value.lower() != top.value.lower()
        ]
        runner_up_score = same_kind_cands[0].score if same_kind_cands else 0.0
        margin = top.score - runner_up_score

        if top.score >= settings.link_accept_score and (
            top.source_type in ("table", "column", "synonym")
            or not same_kind_cands
            or margin >= settings.link_margin
        ):
            le = LinkedEntity(
                raw=raw_phrase,
                matched_ngram=best_ngram,
                resolved_value=top.value,
                target_table=top.target_table,
                target_column=top.target_column,
                entity_type=top.entity_type,
                source_type=top.source_type,
                score=top.score,
            )
            if top.source_type in ("value", "learned"):
                resolved_values.append(le)
            else:
                schema_concepts.append(le)
            if top.target_table and top.target_table not in schema_evidence:
                schema_evidence.append(top.target_table)
        elif top.score >= settings.link_ask_score and top.source_type in ("value", "learned"):
            val_cands = [c for c in best_cands if c.source_type in ("value", "learned")]
            # Dedupe by lower(value)
            deduped_opts: list[LinkCandidate] = []
            seen_vals: set[str] = set()
            for c in val_cands:
                vl = c.value.strip().lower()
                if vl not in seen_vals:
                    seen_vals.add(vl)
                    deduped_opts.append(c)

            # Check if user's term/stem is a prefix of 2+ candidates in the same table.column family
            stems = _stem_tokens(best_ngram)
            stem_tok = stems[0] if stems else best_ngram.lower()
            prefix_matches_by_family: dict[tuple[str, str], list[LinkCandidate]] = {}
            any_prefix_match = False
            for c in deduped_opts:
                words = re.findall(r"[a-z0-9]+", c.normalized_value.lower())
                if any(w.startswith(stem_tok) or w.startswith(best_ngram.lower()) for w in words):
                    any_prefix_match = True
                    fam = (c.target_table, c.target_column)
                    prefix_matches_by_family.setdefault(fam, []).append(c)

            # If 2+ candidates in the same table.column family match the prefix/stem, resolve as ILIKE '%stem%' instead of asking
            best_fam = max(prefix_matches_by_family.items(), key=lambda kv: len(kv[1]), default=None)
            if best_fam and len(best_fam[1]) >= 2:
                rep_cand = best_fam[1][0]
                resolved_values.append(
                    LinkedEntity(
                        raw=raw_phrase,
                        matched_ngram=best_ngram,
                        resolved_value=f"ILIKE '%{stem_tok}%'",
                        target_table=rep_cand.target_table,
                        target_column=rep_cand.target_column,
                        entity_type=rep_cand.entity_type,
                        source_type=rep_cand.source_type,
                        score=rep_cand.score,
                    )
                )
                if rep_cand.target_table and rep_cand.target_table not in schema_evidence:
                    schema_evidence.append(rep_cand.target_table)
                continue

            # Ask only when candidates span different columns/entity types and none is a prefix match
            distinct_families = {(c.target_table, c.target_column, c.entity_type) for c in deduped_opts}
            if len(distinct_families) > 1 and not any_prefix_match:
                logger.info(
                    "[STAGE:value_linking] status=ambiguous ask_raw=%s options=%s vector_disabled=%s",
                    raw_phrase,
                    [o.value for o in deduped_opts[:4]],
                    vector_status["disabled"],
                )
                return LinkingOutcome(
                    status="ambiguous",
                    resolved_values=resolved_values,
                    schema_concepts=schema_concepts,
                    group_terms=group_terms,
                    ask_raw=raw_phrase,
                    ask_options=deduped_opts[:4],
                    schema_evidence_tables=schema_evidence,
                    trace=trace,
                    vector_disabled=vector_status["disabled"],
                )
            # Otherwise resolve to the top candidate instead of blocking with clarification
            resolved_values.append(
                LinkedEntity(
                    raw=raw_phrase,
                    matched_ngram=best_ngram,
                    resolved_value=top.value,
                    target_table=top.target_table,
                    target_column=top.target_column,
                    entity_type=top.entity_type,
                    source_type=top.source_type,
                    score=top.score,
                )
            )
            if top.target_table and top.target_table not in schema_evidence:
                schema_evidence.append(top.target_table)
        else:
            # Fail open before SQL: pass as unresolved_term
            unresolved_terms.append((raw_phrase, best_cands[:3]))
            for c in best_cands[:2]:
                if c.target_table and c.target_table not in schema_evidence:
                    schema_evidence.append(c.target_table)

    logger.info(
        "[STAGE:value_linking] resolved=%s schema_concepts=%s group_terms=%s unresolved=%s vector_disabled=%s",
        [(lv.raw, f"{lv.target_table}.{lv.target_column}", lv.resolved_value) for lv in resolved_values],
        [(sc.raw, sc.target_table) for sc in schema_concepts],
        [gt[0] for gt in group_terms],
        [ut[0] for ut in unresolved_terms],
        vector_status["disabled"],
    )
    return LinkingOutcome(
        status="resolved" if (resolved_values or schema_concepts) else "ok",
        resolved_values=resolved_values,
        schema_concepts=schema_concepts,
        group_terms=group_terms,
        unresolved_terms=unresolved_terms,
        schema_evidence_tables=schema_evidence,
        trace=trace,
        vector_disabled=vector_status["disabled"],
    )


async def record_learned_confirmation(
    *,
    raw_term: str,
    resolved_type: str,
    resolved_value: str,
    target_table: str,
    target_column: str,
    language: str = "unknown",
    is_thumbs_up: bool = False,
) -> None:
    raw_l = (raw_term or "").strip().lower()
    if not raw_l or raw_l == resolved_value.strip().lower():
        return
    pool = await get_pool()
    async with pool.acquire() as conn:
        conf_inc = 0 if is_thumbs_up else 1
        up_inc = 1 if is_thumbs_up else 0
        await conn.execute(
            """
            INSERT INTO chatbot.catalog_learned_terms (
                raw_term, resolved_type, resolved_value, target_table, target_column,
                language, confirmations, thumbs_up, status
            ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, 'candidate')
            ON CONFLICT (raw_term) DO UPDATE SET
                confirmations = chatbot.catalog_learned_terms.confirmations + $7,
                thumbs_up = chatbot.catalog_learned_terms.thumbs_up + $8,
                last_seen = now();
            """,
            raw_l,
            resolved_type,
            resolved_value,
            target_table,
            target_column,
            language,
            conf_inc,
            up_inc,
        )
        await conn.execute(
            """
            UPDATE chatbot.catalog_learned_terms
            SET status = 'approved'
            WHERE raw_term = $1
              AND confirmations >= $2
              AND thumbs_down = 0;
            """,
            raw_l,
            settings.learn_promote_min,
        )


async def demote_learned_links(raw_terms: list[str]) -> None:
    if not raw_terms:
        return
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            """
            UPDATE chatbot.catalog_learned_terms
            SET thumbs_down = thumbs_down + 1,
                status = 'demoted',
                last_seen = now()
            WHERE raw_term = ANY($1::text[]);
            """,
            [t.lower() for t in raw_terms],
        )
