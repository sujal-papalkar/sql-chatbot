"""
Data-driven vocabulary for SymSpell normalization (A1).
Built at catalog-build time from catalog_tables, catalog_columns, catalog_values,
catalog_synonyms, and approved catalog_learned_terms, combined with SymSpell's
bundled English frequency dictionary.
"""
from __future__ import annotations

import importlib.resources
import logging
import math
import re

from symspellpy import SymSpell, Verbosity

from app.core.config import settings
from app.core.db import get_pool

logger = logging.getLogger("sql_chatbot.catalog.vocab")

_DOMAIN_FREQ = 10_000_000_000
_vocab_cache: tuple[str, SymSpell, set[str], dict[str, float]] | None = None


def _bundled_dict_path() -> str | None:
    try:
        pkg = importlib.resources.files("symspellpy")
        p = pkg / "frequency_dictionary_en_82_765.txt"
        if p.is_file():
            return str(p)
    except Exception:
        pass
    return None


def invalidate_vocab_cache() -> None:
    global _vocab_cache
    _vocab_cache = None


async def build_catalog_vocab(conn) -> int:
    """Populates chatbot.catalog_vocab (with IDF doc_freq) from catalog metadata and approved learned terms."""
    terms: dict[str, tuple[int, str]] = {}
    doc_freq: dict[str, int] = {}

    def _add_words(text: str, freq: int, src: str, count_doc: bool = False) -> None:
        seen_in_doc: set[str] = set()
        for w in re.findall(r"[a-z]{2,}", (text or "").lower()):
            if w not in terms or freq > terms[w][0]:
                terms[w] = (freq, src)
            if count_doc and w not in seen_in_doc:
                seen_in_doc.add(w)
                doc_freq[w] = doc_freq.get(w, 0) + 1

    t_rows = await conn.fetch("SELECT table_name, description FROM chatbot.catalog_tables WHERE kind != 'security';")
    for r in t_rows:
        _add_words(f"{r['table_name'].replace('_', ' ')} {r['description']}", _DOMAIN_FREQ, "table", count_doc=True)

    c_rows = await conn.fetch("SELECT column_name, description FROM chatbot.catalog_columns WHERE NOT is_sensitive;")
    for r in c_rows:
        _add_words(f"{r['column_name'].replace('_', ' ')} {r['description']}", _DOMAIN_FREQ, "column", count_doc=True)

    v_rows = await conn.fetch("SELECT normalized_value FROM chatbot.catalog_values;")
    for r in v_rows:
        _add_words(r["normalized_value"], _DOMAIN_FREQ, "value")

    s_rows = await conn.fetch("SELECT keyword FROM chatbot.catalog_synonyms;")
    for r in s_rows:
        _add_words(r["keyword"], _DOMAIN_FREQ, "synonym")

    try:
        l_rows = await conn.fetch("SELECT raw_term, resolved_value FROM chatbot.catalog_learned_terms WHERE status = 'approved';")
        for r in l_rows:
            _add_words(r["raw_term"], _DOMAIN_FREQ, "learned")
            _add_words(r["resolved_value"], _DOMAIN_FREQ, "learned")
    except Exception:
        pass

    await conn.execute("DELETE FROM chatbot.catalog_vocab;")
    for term, (freq, src) in terms.items():
        df = doc_freq.get(term, 1)
        await conn.execute(
            """
            INSERT INTO chatbot.catalog_vocab (term, freq, source, doc_freq)
            VALUES ($1, $2, $3, $4)
            ON CONFLICT (term) DO UPDATE SET
                freq = GREATEST(chatbot.catalog_vocab.freq, EXCLUDED.freq),
                doc_freq = EXCLUDED.doc_freq;
            """,
            term,
            freq,
            src,
            df,
        )
    invalidate_vocab_cache()
    return len(terms)


async def get_symspell(catalog_version: str = "") -> tuple[SymSpell, set[str]]:
    global _vocab_cache
    if _vocab_cache is not None and _vocab_cache[0] == catalog_version:
        return _vocab_cache[1], _vocab_cache[2]

    max_dist = settings.symspell_max_edit_distance
    sym = SymSpell(max_dictionary_edit_distance=max_dist, prefix_length=7)
    all_terms: set[str] = set()
    idf_map: dict[str, float] = {}

    dict_path = _bundled_dict_path()
    if dict_path:
        sym.load_dictionary(dict_path, term_index=0, count_index=1)
        with open(dict_path, "r", encoding="utf-8") as f:
            for line in f:
                parts = line.split()
                if parts:
                    all_terms.add(parts[0].lower())

    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            total_docs = int(await conn.fetchval("SELECT GREATEST(COUNT(*), 1) FROM chatbot.catalog_tables;") or 1) + int(
                await conn.fetchval("SELECT GREATEST(COUNT(*), 1) FROM chatbot.catalog_columns;") or 1
            )
            rows = await conn.fetch("SELECT term, freq, doc_freq FROM chatbot.catalog_vocab;")
        for r in rows:
            t = r["term"].lower()
            sym.create_dictionary_entry(t, int(r["freq"]))
            all_terms.add(t)
            df = max(1, int(r["doc_freq"] or 1))
            idf_map[t] = max(0.05, math.log((total_docs + 1) / (df + 1)))
    except Exception as e:
        logger.debug("Catalog vocab load skipped: %s", e)

    _vocab_cache = (catalog_version, sym, all_terms, idf_map)
    return sym, all_terms


async def get_idf_weights(catalog_version: str = "") -> dict[str, float]:
    await get_symspell(catalog_version)
    return _vocab_cache[3] if _vocab_cache is not None else {}


def lookup_term(sym: SymSpell, token: str) -> tuple[str, int]:
    """Returns (best_suggestion, edit_distance). Returns ('', 999) if none."""
    suggestions = sym.lookup(token.lower(), Verbosity.TOP, max_edit_distance=settings.symspell_max_edit_distance)
    if suggestions:
        return suggestions[0].term, suggestions[0].distance
    return "", 999
