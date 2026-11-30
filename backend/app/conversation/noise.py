"""
Deterministic Noise Detector (A2, no LLM).
Classifies tokens against the catalog+English SymSpell vocabulary and computes noise_score.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from app.catalog.vocab import get_symspell, lookup_term
from app.core.config import settings


@dataclass
class NoiseReport:
    noise_score: float
    total_tokens: int
    known_tokens: list[str] = field(default_factory=list)
    near_known_tokens: list[tuple[str, str]] = field(default_factory=list)  # (raw, suggestion)
    unknown_tokens: list[str] = field(default_factory=list)
    non_latin_tokens: list[str] = field(default_factory=list)
    is_noisy: bool = False
    is_transliteration: bool = False


def _is_pronounceable(word: str) -> bool:
    return bool(re.search(r"[aeiouy]", word.lower())) and len(word) >= 3


async def analyze_noise(masked_text: str, catalog_version: str = "") -> NoiseReport:
    # Strip PII placeholders, dates, and numbers before tokenizing
    cleaned = re.sub(r"<[A-Z_]+_\d+>", " ", masked_text or "")
    cleaned = re.sub(r"\b\d{1,4}[-/]\d{1,2}[-/]\d{1,4}\b", " ", cleaned)
    cleaned = re.sub(r"\b\d+(?:\.\d+)?\b", " ", cleaned)

    raw_tokens = [t for t in re.findall(r"[^\s.,!?;:\"'()\[\]{}]+", cleaned) if t]
    if not raw_tokens:
        return NoiseReport(noise_score=0.0, total_tokens=0)

    sym, vocab_terms = await get_symspell(catalog_version)

    known: list[str] = []
    near_known: list[tuple[str, str]] = []
    unknown: list[str] = []
    non_latin: list[str] = []

    for tok in raw_tokens:
        if any(ord(ch) > 127 for ch in tok):
            non_latin.append(tok)
            continue
        low = tok.lower()
        if low in vocab_terms or (len(low) <= 2 and low.isalpha()):
            known.append(tok)
            continue
        sugg, dist = lookup_term(sym, low)
        if sugg and 0 < dist <= settings.symspell_max_edit_distance:
            near_known.append((tok, sugg))
        elif sugg and dist == 0:
            known.append(tok)
        else:
            unknown.append(tok)

    total = len(raw_tokens)
    noisy_count = len(near_known) + len(unknown) + len(non_latin)
    score = noisy_count / total
    pronounceable_unknown = sum(1 for u in unknown if _is_pronounceable(u))
    is_translit = (pronounceable_unknown / total) >= 0.30 and len(unknown) >= 2

    return NoiseReport(
        noise_score=round(score, 4),
        total_tokens=total,
        known_tokens=known,
        near_known_tokens=near_known,
        unknown_tokens=unknown,
        non_latin_tokens=non_latin,
        is_noisy=score >= settings.noise_threshold,
        is_transliteration=is_translit,
    )
