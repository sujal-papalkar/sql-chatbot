"""
Centralized, PII-safe logging configuration for the Clinical NL2SQL Chatbot.
- Writes correlated logs (`request_id`) to both FastAPI terminal and rotating log files:
  - `logs/chatbot.log` (all logs at configured level)
  - `logs/errors.log` (ERROR and above)
- Redacts credentials, bearer tokens, JWTs, API keys, and DSN passwords.
- Supports dev-only sanitized prompt context logging.
"""
from __future__ import annotations

import contextvars
import logging
import os
import re
import uuid
from logging.handlers import RotatingFileHandler
from pathlib import Path

_request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="-")

_LOG_FORMAT = "%(asctime)s | %(levelname)-8s | [req=%(request_id)s] | %(name)s | %(message)s"
_DEFAULT_MAX_BYTES = 10 * 1024 * 1024  # 10 MB
_DEFAULT_BACKUP_COUNT = 5

_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
LOGS_DIR = _BACKEND_DIR / "logs"
CHATBOT_LOG_FILE = LOGS_DIR / "chatbot.log"
ERRORS_LOG_FILE = LOGS_DIR / "errors.log"

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"Bearer\s+[A-Za-z0-9\-._~+/]+=*", re.IGNORECASE), "Bearer [REDACTED]"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"), "[REDACTED_JWT]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"(postgres(?:ql)?://[^:\s/]+:)([^@\s]+)(@)", re.IGNORECASE), r"\1[REDACTED]\3"),
    (re.compile(r"(?i)\b(password|passwd|secret|api_key|refresh_token|access_token)\s*[:=]\s*['\"]?([^\s,'\";]+)['\"]?"), r"\1=[REDACTED]"),
)


from contextlib import contextmanager


def set_request_id(req_id: str | None = None) -> str:
    val = (req_id or "").strip() or uuid.uuid4().hex[:12]
    _request_id_var.set(val)
    return val


def get_request_id() -> str:
    return _request_id_var.get()


@contextmanager
def request_id_scope(req_id: str | None = None):
    """Bind a fresh request_id for the current async/sync scope if none is active, then restore."""
    if get_request_id() != "-":
        yield get_request_id()
        return
    val = (req_id or "").strip() or uuid.uuid4().hex[:12]
    token = _request_id_var.set(val)
    try:
        yield val
    finally:
        _request_id_var.reset(token)


def sanitize_for_log(text: str | None, *, max_len: int = 2000) -> str:
    """Scrub secrets/credentials and bound log payload length."""
    if not text:
        return ""
    cleaned = str(text)
    for pattern, repl in _SECRET_PATTERNS:
        cleaned = pattern.sub(repl, cleaned)
    if len(cleaned) > max_len:
        return cleaned[:max_len] + f"... [truncated {len(cleaned) - max_len} chars]"
    return cleaned


class RequestIdFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = get_request_id()
        return True


class SensitiveDataFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str) and not record.args:
            record.msg = sanitize_for_log(record.msg, max_len=8000)
        else:
            try:
                formatted = record.getMessage()
                sanitized = sanitize_for_log(formatted, max_len=8000)
                if sanitized != formatted:
                    record.msg = sanitized
                    record.args = ()
            except Exception:
                pass
        return True


def _resolve_log_level(level: int | str | None) -> int:
    if isinstance(level, int):
        return level
    raw = str(level or os.environ.get("LOG_LEVEL") or "INFO").strip().upper()
    return getattr(logging, raw, logging.INFO)


def configure_logging(level: int | str | None = None) -> None:
    """Configure terminal + rotating file handlers (`chatbot.log`, `errors.log`) idempotently."""
    resolved_level = _resolve_log_level(level)
    LOGS_DIR.mkdir(parents=True, exist_ok=True)

    root = logging.getLogger()
    root.setLevel(resolved_level)

    formatter = logging.Formatter(_LOG_FORMAT)
    req_filter = RequestIdFilter()
    sec_filter = SensitiveDataFilter()

    has_stream = any(isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler) for h in root.handlers)
    has_chatbot_file = any(
        isinstance(h, RotatingFileHandler) and Path(getattr(h, "baseFilename", "")) == CHATBOT_LOG_FILE
        for h in root.handlers
    )
    has_error_file = any(
        isinstance(h, RotatingFileHandler) and Path(getattr(h, "baseFilename", "")) == ERRORS_LOG_FILE
        for h in root.handlers
    )

    if not has_stream:
        stream_handler = logging.StreamHandler()
        stream_handler.setLevel(resolved_level)
        stream_handler.setFormatter(formatter)
        root.addHandler(stream_handler)

    if not has_chatbot_file:
        chatbot_handler = RotatingFileHandler(
            CHATBOT_LOG_FILE,
            maxBytes=_DEFAULT_MAX_BYTES,
            backupCount=_DEFAULT_BACKUP_COUNT,
            encoding="utf-8",
        )
        chatbot_handler.setLevel(resolved_level)
        chatbot_handler.setFormatter(formatter)
        root.addHandler(chatbot_handler)

    if not has_error_file:
        error_handler = RotatingFileHandler(
            ERRORS_LOG_FILE,
            maxBytes=_DEFAULT_MAX_BYTES,
            backupCount=_DEFAULT_BACKUP_COUNT,
            encoding="utf-8",
        )
        error_handler.setLevel(logging.ERROR)
        error_handler.setFormatter(formatter)
        root.addHandler(error_handler)

    for h in root.handlers:
        h.addFilter(req_filter)
        h.addFilter(sec_filter)


def get_logger(component: str) -> logging.Logger:
    """Return a namespaced component logger (`sql_chatbot.<component>`)."""
    name = component if component.startswith("sql_chatbot") else f"sql_chatbot.{component}"
    return logging.getLogger(name)
