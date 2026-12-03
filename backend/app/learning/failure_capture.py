"""Sanitized failure capture for failed NL2SQL turns and exhausted repairs."""
from __future__ import annotations

from typing import Any

from app.core.logger import get_logger, sanitize_for_log

_log = get_logger("learning.failure_capture")


def capture_failure(
    *,
    reason_code: str,
    detail: str,
    standalone_question: str,
    catalog_version: str,
    agent_history: list[str] | None = None,
) -> dict[str, Any]:
    """Emit a sanitized, PII-free failure event for diagnostics and review."""
    payload = {
        "reason_code": reason_code,
        "detail": sanitize_for_log(detail, max_len=300),
        "question": sanitize_for_log(standalone_question, max_len=300),
        "catalog_version": catalog_version,
        "agent_history": agent_history or [],
    }
    _log.warning("[LEARNING:failure_capture] %s", payload)
    return payload
