"""Central logging configuration.

Default behavior: nothing changes — Python's default human-readable output
stays. When ``LOG_FORMAT=json`` is set, records render as single-line JSON
with service/level/logger context so containers/journald can ship them to
any log aggregator without a parser per service.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone


class JsonFormatter(logging.Formatter):
    """Compact one-line JSON record formatter."""

    def __init__(self, service: str):
        super().__init__()
        self.service = service

    def format(self, record: logging.LogRecord) -> str:
        from quantlab.observability import get_request_id

        payload = {
            "ts": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "service": self.service,
            "logger": record.name,
            "message": record.getMessage(),
        }
        rid = get_request_id()
        if rid:
            payload["request_id"] = rid
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=True)


def configure_logging(service: str) -> None:
    """Apply JSON formatting when LOG_FORMAT=json; otherwise leave the
    process defaults untouched."""
    if os.environ.get("LOG_FORMAT", "").strip().lower() != "json":
        return
    root = logging.getLogger()
    # Never stack duplicate handlers if called twice in one process.
    for h in list(root.handlers):
        root.removeHandler(h)
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter(service))
    root.addHandler(handler)
    root.setLevel(os.environ.get("LOG_LEVEL", "INFO").upper())
