import logging
from logging.handlers import RotatingFileHandler

from app.core.logger import (
    CHATBOT_LOG_FILE,
    ERRORS_LOG_FILE,
    configure_logging,
    get_logger,
    sanitize_for_log,
    set_request_id,
)


def test_configure_logging_creates_rotating_files_and_correlates_request_id():
    configure_logging(logging.INFO)
    assert CHATBOT_LOG_FILE.exists()
    assert ERRORS_LOG_FILE.exists()

    root = logging.getLogger()
    rotating = [h for h in root.handlers if isinstance(h, RotatingFileHandler)]
    assert len(rotating) >= 2

    req_id = set_request_id("req_test_991")
    assert req_id == "req_test_991"

    log = get_logger("test.observability")
    log.info("Stage test with Bearer super_secret_token_123 and sk-1234567890abcdef1234")
    log.error("Simulated error with postgresql://admin:my_secret_pw@localhost:5432/db")

    for h in root.handlers:
        h.flush()

    chatbot_text = CHATBOT_LOG_FILE.read_text(encoding="utf-8")
    errors_text = ERRORS_LOG_FILE.read_text(encoding="utf-8")

    assert "[req=req_test_991]" in chatbot_text
    assert "super_secret_token_123" not in chatbot_text
    assert "sk-1234567890abcdef1234" not in chatbot_text
    assert "my_secret_pw" not in chatbot_text
    assert "Bearer [REDACTED]" in chatbot_text
    assert "[REDACTED_API_KEY]" in chatbot_text

    assert "[req=req_test_991]" in errors_text
    assert "my_secret_pw" not in errors_text
    assert "Stage test with Bearer" not in errors_text


def test_sanitize_for_log_redacts_secrets():
    raw = "Authorization: Bearer abc.def.ghi password=secretpass key=sk-abcdefghijklmno"
    clean = sanitize_for_log(raw)
    assert "abc.def.ghi" not in clean
    assert "secretpass" not in clean
    assert "sk-abcdefghijklmno" not in clean
