"""Prompt-injection defense: sanitize, truncate, and XML-wrap untrusted telemetry."""

import json
import re
from typing import Any
from urllib.parse import urlsplit, urlunsplit

MAX_TELEMETRY_STR_LEN = 120
UNTRUSTED_OPEN_TAG = "<untrusted_telemetry_data>"
UNTRUSTED_CLOSE_TAG = "</untrusted_telemetry_data>"

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f\u200b-\u200f\u202a-\u202e\ufeff]")
_UNTRUSTED_TAG_RE = re.compile(
    r"<\s*/?\s*untrusted_telemetry_data\b[^>]*>",
    flags=re.IGNORECASE,
)
_CLOSING_TAG_RE = re.compile(r"<\s*/\s*([a-zA-Z0-9_:-]+)[^>]*>")
_WHITESPACE_RE = re.compile(r"\s+")


def sanitize_text(value: str | None, max_len: int = MAX_TELEMETRY_STR_LEN) -> str:
    """Strip control chars, neutralize closing XML tags, collapse spaces, and truncate."""
    if value is None:
        return ""

    text = _CONTROL_CHARS_RE.sub(" ", str(value))
    text = _UNTRUSTED_TAG_RE.sub(" ", text)
    text = _CLOSING_TAG_RE.sub(r"[/\1]", text)
    text = _WHITESPACE_RE.sub(" ", text).strip()

    if max_len <= 0:
        return ""
    if len(text) <= max_len:
        return text
    if max_len == 1:
        return text[:1]
    return text[: max_len - 1].rstrip() + "…"


def strip_url_query(value: str | None, max_len: int = 160) -> str | None:
    """Strip query strings and fragments from URLs (and URL-like titles) to protect privacy."""
    if value is None:
        return None
    text = _CONTROL_CHARS_RE.sub(" ", str(value)).strip()
    if not text:
        return ""

    lowered = text.lower()
    if lowered.startswith(("http://", "https://")):
        parsed = urlsplit(text)
        cleaned = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))
    elif lowered.startswith("localhost:"):
        parsed = urlsplit(f"http://{text}")
        cleaned = f"{parsed.netloc}{parsed.path}"
    else:
        return text

    if max_len > 0 and len(cleaned) > max_len:
        return cleaned[: max_len - 1].rstrip() + "…"
    return cleaned


def sanitize_value(obj: Any, max_len: int = MAX_TELEMETRY_STR_LEN) -> Any:
    """Recursively sanitize all strings inside dicts, lists, and tuples."""
    if isinstance(obj, str):
        return sanitize_text(obj, max_len=max_len)
    if isinstance(obj, dict):
        return {
            (sanitize_text(k, max_len=max_len) if isinstance(k, str) else k): sanitize_value(
                v, max_len=max_len
            )
            for k, v in obj.items()
        }
    if isinstance(obj, (list, tuple)):
        return [sanitize_value(item, max_len=max_len) for item in obj]
    return obj


def wrap_untrusted_telemetry(data: Any, max_len: int = MAX_TELEMETRY_STR_LEN) -> str:
    """Sanitize telemetry payload and wrap it inside explicit XML boundaries."""
    sanitized = sanitize_value(data, max_len=max_len)
    serialized = json.dumps(sanitized, ensure_ascii=False, separators=(",", ":"))
    return f"{UNTRUSTED_OPEN_TAG}\n{serialized}\n{UNTRUSTED_CLOSE_TAG}"
