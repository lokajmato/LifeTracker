"""Rotating developer log configuration with automatic secret redaction."""

from __future__ import annotations

import logging
import re
from collections import deque
from logging.handlers import RotatingFileHandler
from pathlib import Path

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"bot\d+:[A-Za-z0-9_-]{20,}"), "bot[REDACTED]"),
    (re.compile(r"(Bearer\s+)[^\s\"']+"), r"\1[REDACTED]"),
    (re.compile(r"(ApiKey\s+)[^\s\"']+"), r"\1[REDACTED]"),
    (re.compile(r"AIza[0-9A-Za-z_-]{20,}"), "[REDACTED_GEMINI_KEY]"),
)

_LOG_FORMAT = "%(asctime)s %(levelname)s [%(name)s] %(message)s"


def redact_secrets(text: str) -> str:
    """Replace Telegram, Bearer, Garmin ApiKey, and Gemini secrets with placeholders."""
    cleaned = text
    for pattern, replacement in _SECRET_PATTERNS:
        cleaned = pattern.sub(replacement, cleaned)
    return cleaned


class SecretRedactingFilter(logging.Filter):
    """Logging filter that strips secrets from formatted log messages."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
        except (TypeError, ValueError):
            rendered = str(record.msg)
        redacted = redact_secrets(rendered)
        if redacted != rendered:
            record.msg = redacted
            record.args = ()
        return True


def resolve_log_path(database_path: str) -> Path | None:
    """Return the rotating developer log file path alongside the SQLite database."""
    if not database_path or database_path == ":memory:":
        return None
    return Path(database_path).expanduser().parent / "lifetracker.log"


def configure_logging(log_level: str, database_path: str) -> Path | None:
    """Configure stdout + rotating file developer logs with secret redaction."""
    level = getattr(logging, log_level.upper(), logging.INFO)
    root = logging.getLogger()
    root.setLevel(level)

    formatter = logging.Formatter(_LOG_FORMAT)
    redactor = SecretRedactingFilter()

    for existing in list(root.handlers):
        root.removeHandler(existing)
        try:
            existing.close()
        except OSError:
            pass

    stream_handler = logging.StreamHandler()
    stream_handler.setLevel(level)
    stream_handler.setFormatter(formatter)
    stream_handler.addFilter(redactor)
    root.addHandler(stream_handler)

    log_path = resolve_log_path(database_path)
    if log_path is not None:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            log_path,
            maxBytes=2 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
        )
        file_handler.setLevel(level)
        file_handler.setFormatter(formatter)
        file_handler.addFilter(redactor)
        root.addHandler(file_handler)

    # Prevent httpx INFO logs from emitting Telegram Bot API URLs containing bot tokens.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpx2").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    return log_path


def read_recent_logs(log_path: Path | None, lines: int = 30) -> str:
    """Return the last N redacted log lines from lifetracker.log."""
    bounded = min(max(1, lines), 80)
    if log_path is None or not log_path.exists():
        return "Zatiaľ neexistuje súbor s vývojárskymi logmi."

    with log_path.open("r", encoding="utf-8", errors="replace") as handle:
        tail = list(deque(handle, maxlen=bounded))

    if not tail:
        return "Vývojársky log je zatiaľ prázdny."

    cleaned = redact_secrets("".join(tail).rstrip())
    return f"🧾 Posledných {len(tail)} riadkov logu:\n{cleaned}"
