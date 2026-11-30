"""
Deterministic complexity gate: decides whether a question goes directly to the SQL writer
or through the planner first.
"""
from __future__ import annotations

import re

from app.catalog.models import RetrievalResult


def is_complex_question(
    standalone_question: str,
    retrieval: RetrievalResult,
    intent_parts: int = 1,
) -> bool:
    if intent_parts > 1:
        return True

    q = standalone_question.lower()
    if re.search(r"\b(compare|versus|vs\.?|difference between|both .* and .* separately)\b", q):
        return True

    if re.search(r"\b(and also|as well as|additionally|separately)\b", q):
        return True

    return False
