"""
Deterministic export/format intent detector.
Only matches genuine pure export commands or affirmative replies to an active `offer_export` pending action.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal

from app.conversation.models import PendingAction

_AFFIRMATIVES = {
    "yes", "y", "yeah", "yep", "yup", "ok", "okay", "sure", "please",
    "go ahead", "do it", "yes please", "sure please", "ok please",
}

_FORMAT_MAP: dict[str, Literal["pdf", "excel", "word"]] = {
    "pdf": "pdf",
    "excel": "excel",
    "xlsx": "excel",
    "xls": "excel",
    "spreadsheet": "excel",
    "word": "word",
    "docx": "word",
    "doc": "word",
}

_EXPORT_VERBS = {
    "export", "download", "save", "generate", "convert", "create",
    "make", "give", "send", "get", "prepare", "print",
}

_FILLER_WORDS = {
    "me", "this", "these", "those", "that", "it", "the", "a", "an",
    "results", "result", "data", "report", "reports", "table", "tables",
    "file", "document", "as", "to", "in", "into", "for", "format", "please", "pls",
}


@dataclass(frozen=True)
class ExportDetection:
    is_export: bool
    format: Literal["pdf", "excel", "word"] | None = None
    reason: str = ""


def _is_pending_active(pending: PendingAction | None, now: datetime | None = None) -> bool:
    if pending is None:
        return False
    cur = now or datetime.now(timezone.utc)
    exp = pending.expires_at
    if exp.tzinfo is None:
        exp = exp.replace(tzinfo=timezone.utc)
    return exp > cur


def detect_export_intent(
    message: str,
    pending_action: PendingAction | None = None,
    now: datetime | None = None,
) -> ExportDetection:
    text = (message or "").strip()
    if not text:
        return ExportDetection(False)

    lower = re.sub(r"[^\w\s]", " ", text.lower())
    words = [w for w in lower.split() if w]
    if not words:
        return ExportDetection(False)

    norm_phrase = " ".join(words)

    # 1. Affirmative reply ("yes", "ok", "sure") ONLY triggers export when pending_action == offer_export
    if norm_phrase in _AFFIRMATIVES:
        if pending_action and pending_action.type == "offer_export" and _is_pending_active(pending_action, now):
            fmt: Literal["pdf", "excel", "word"] = "pdf"
            if pending_action.options:
                opt_val = pending_action.options[0].value.lower()
                if opt_val in _FORMAT_MAP:
                    fmt = _FORMAT_MAP[opt_val]
            return ExportDetection(True, fmt, "affirmative_pending_offer")
        return ExportDetection(False)

    # 2. Pure export command: every token must be an export verb, a format keyword, or filler
    #    (prevents false positives like "show patients who prefer word of mouth" or "give me excel patients")
    if len(words) > 8:
        return ExportDetection(False)

    detected_fmt: Literal["pdf", "excel", "word"] | None = None
    has_verb = False

    for w in words:
        if w in _FORMAT_MAP:
            detected_fmt = _FORMAT_MAP[w]
        elif w in _EXPORT_VERBS:
            has_verb = True
        elif w in _FILLER_WORDS:
            continue
        else:
            # Any clinical/domain/unknown word (e.g. "patients", "mouth", "diabetes") disqualifies pure export
            return ExportDetection(False)

    if detected_fmt is None:
        return ExportDetection(False)

    # Allow bare format reply ("pdf", "in excel", "as word") when user was offered export or just says "<format>"
    if has_verb or len(words) <= 2 or (pending_action and pending_action.type == "offer_export" and _is_pending_active(pending_action, now)):
        return ExportDetection(True, detected_fmt, "pure_export_command")

    return ExportDetection(False)
