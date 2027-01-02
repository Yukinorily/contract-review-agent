"""Log / audit scrubbing for credentials and secret-like values (v1.3, P0-4).

Audit payloads and query logs are persisted in plain SQLite. Users sometimes
paste API keys, bearer tokens or passwords into a chat message, which would
otherwise end up in ``query_logs.question`` or an ``audit_log`` payload. These
helpers mask obvious secret shapes before anything is written to disk.
"""
from __future__ import annotations

import re
from typing import Any

MASK = "***REDACTED***"

_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # OpenAI / DashScope style keys
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}"), MASK),
    # GitHub tokens
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{16,}"), MASK),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{16,}"), MASK),
    # Generic bearer tokens
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-]{12,}"), "Bearer " + MASK),
    # key=value / password: value patterns
    (
        re.compile(
            r"(?i)\b(api[_-]?key|access[_-]?token|refresh[_-]?token|secret|password|passwd|pwd)"
            r"(\s*[=:]\s*)([^\s&,;\"']{4,})"
        ),
        r"\1\2" + MASK,
    ),
    # Fernet-like or long base64-ish secrets assigned to token fields in JSON
    (re.compile(r'("(?:token|password|api_key|secret)"\s*:\s*")([^"]{6,})(")'), r"\1" + MASK + r"\3"),
)


def scrub_text(text: Any) -> Any:
    """Mask secret-looking substrings inside a string (non-strings pass through)."""
    if not isinstance(text, str) or not text:
        return text
    result = text
    for pattern, replacement in _PATTERNS:
        result = pattern.sub(replacement, result)
    return result


_SENSITIVE_KEYS = {
    "password", "passwd", "pwd", "password_hash", "token", "access_token",
    "refresh_token", "api_key", "apikey", "secret", "client_secret",
    "authorization", "csrf", "session",
}


def scrub_value(value: Any, *, _depth: int = 0) -> Any:
    """Recursively scrub dicts / lists / strings (bounded depth)."""
    if _depth > 6:
        return value
    if isinstance(value, str):
        return scrub_text(value)
    if isinstance(value, dict):
        cleaned: dict = {}
        for key, item in value.items():
            if isinstance(key, str) and key.strip().lower() in _SENSITIVE_KEYS and item not in (None, ""):
                cleaned[key] = MASK
            else:
                cleaned[scrub_text(key) if isinstance(key, str) else key] = scrub_value(
                    item, _depth=_depth + 1
                )
        return cleaned
    if isinstance(value, (list, tuple)):
        return [scrub_value(item, _depth=_depth + 1) for item in value]
    return value
