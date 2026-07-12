"""Logging setup — stdout + rotating file. Structured key=val format.

Events use record.msg as the event name; structured fields are passed via
`extra=`. The formatter renders them as space-separated `key=value` pairs,
which greps cleanly during a 24h audit.
"""

from __future__ import annotations

import logging
import logging.handlers
import sys
from datetime import datetime, timezone
from pathlib import Path

# Standard LogRecord attributes — anything outside this set we treat as
# structured payload and render as key=val.
_STANDARD_LOGRECORD_ATTRS = {
    "name", "msg", "args", "levelname", "levelno", "pathname", "filename",
    "module", "exc_info", "exc_text", "stack_info", "lineno", "funcName",
    "created", "msecs", "relativeCreated", "thread", "threadName",
    "processName", "process", "taskName",
}


def _format_value(v: object) -> str:
    """Render one structured field. Values containing whitespace are quoted
    so the key=val pairing stays unambiguous when piped through grep/awk."""
    if isinstance(v, bool):
        return "true" if v else "false"
    if v is None:
        return "null"
    s = str(v)
    if any(c in s for c in " \t\n\"\\") or "=" in s:
        return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return s


class StructuredFormatter(logging.Formatter):
    """Format: `<ISO-utc> <LEVEL> <event_name> k=v k=v ...`."""

    def format(self, record: logging.LogRecord) -> str:
        ts = datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(timespec="milliseconds")
        event = record.getMessage()
        kv_parts = [
            f"{k}={_format_value(v)}"
            for k, v in record.__dict__.items()
            if k not in _STANDARD_LOGRECORD_ATTRS and not k.startswith("_")
        ]
        line = f"{ts} {record.levelname} {event}"
        if kv_parts:
            line = f"{line} " + " ".join(kv_parts)
        if record.exc_info:
            line = f"{line}\n{self.formatException(record.exc_info)}"
        return line


def setup(log_dir: Path, level: str = "INFO") -> None:
    """Configure the root logger. Idempotent — repeated calls replace handlers."""
    log_dir.mkdir(parents=True, exist_ok=True)

    root = logging.getLogger()
    root.setLevel(getattr(logging, level, logging.INFO))

    # Remove any pre-existing handlers (e.g. from uvicorn's basicConfig fallback).
    for h in list(root.handlers):
        root.removeHandler(h)

    fmt = StructuredFormatter()

    stdout_handler = logging.StreamHandler(sys.stdout)
    stdout_handler.setFormatter(fmt)
    root.addHandler(stdout_handler)

    file_handler = logging.handlers.TimedRotatingFileHandler(
        filename=log_dir / "orchestrator.log",
        when="midnight",
        backupCount=14,
        encoding="utf-8",
        utc=True,
    )
    file_handler.setFormatter(fmt)
    root.addHandler(file_handler)

    # Tame uvicorn's noisy access log — we have our own request logging path.
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
    logging.getLogger("uvicorn.error").setLevel(logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
