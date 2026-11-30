import contextvars
import logging
import uuid

_request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="-")


def set_request_id(req_id: str | None = None) -> str:
    val = req_id or uuid.uuid4().hex[:12]
    _request_id_var.set(val)
    return val


def get_request_id() -> str:
    return _request_id_var.get()


class RequestIdFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = get_request_id()
        return True


def configure_logging(level: int = logging.INFO) -> None:
    root = logging.getLogger()
    if not root.handlers:
        logging.basicConfig(
            level=level,
            format="%(asctime)s %(levelname)s [req=%(request_id)s] %(name)s: %(message)s",
        )
    req_filter = RequestIdFilter()
    for h in root.handlers:
        h.addFilter(req_filter)
