"""Logging setup with secret redaction."""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable

# Patterns that must never appear in logs.
# Telegram bot tokens in API URLs (httpx logs "GET https://api.telegram.org/bot<token>/getUpdates").
_TELEGRAM_BOT_TOKEN_IN_URL = re.compile(
    r"(?i)(/bot)(\d+:[A-Za-z0-9_-]+)"
)

_REDACT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"mtb_live_[A-Za-z0-9_\-]+", re.IGNORECASE),
    re.compile(
        r"(?i)(api[_-]?key|api[_-]?secret|secret|passphrase|password|token|bearer)"
        r"(\s*[:=]\s*)([^\s,;'\"]+)"
    ),
    re.compile(
        r"(?i)(SIGNALPILOT_(?:MTB_API_KEY|EXCHANGE_API_KEY|EXCHANGE_API_SECRET|"
        r"EXCHANGE_PASSPHRASE|SIGNING_SECRET|TELEGRAM_BOT_TOKEN))"
        r"(\s*[:=]\s*)([^\s,;'\"]+)"
    ),
)

_KC_API_HEADER_VALUE = re.compile(r"KC-API-(?:SIGN|KEY|PASSPHRASE)=[^\s]+", re.IGNORECASE)

REDACTED = "***REDACTED***"


def redact_text(text: str) -> str:
    """Replace secret-looking substrings."""
    out = text
    out = _TELEGRAM_BOT_TOKEN_IN_URL.sub(rf"\1{REDACTED}", out)
    # MTB live keys first (standalone).
    out = _REDACT_PATTERNS[0].sub(REDACTED, out)
    for pattern in _REDACT_PATTERNS[1:]:
        out = pattern.sub(lambda m: f"{m.group(1)}{m.group(2)}{REDACTED}", out)
    out = _KC_API_HEADER_VALUE.sub(
        lambda m: m.group(0).rsplit("=", 1)[0] + "=" + REDACTED,
        out,
    )
    return out


class RedactingFilter(logging.Filter):
    """Logging filter that redacts keys/secrets/tokens from the final message.

    Formats the record first, then redacts, then clears args so handlers do not
    re-apply %-formatting to an already-rendered (and possibly %-free) string.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
        except Exception:
            rendered = str(record.msg)
        record.msg = redact_text(rendered)
        record.args = ()
        return True


def setup_logging(
    level: int = logging.INFO,
    *,
    handlers: Iterable[logging.Handler] | None = None,
) -> None:
    """Configure root logger with redaction on all handlers."""
    root = logging.getLogger()
    root.setLevel(level)
    redactor = RedactingFilter()

    target_handlers: list[logging.Handler]
    if handlers is None:
        if not root.handlers:
            stream_handler = logging.StreamHandler()
            stream_handler.setFormatter(
                logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s")
            )
            root.addHandler(stream_handler)
        target_handlers = list(root.handlers)
    else:
        root.handlers.clear()
        for handler in handlers:
            root.addHandler(handler)
        target_handlers = list(handlers)

    for handler in target_handlers:
        # Avoid stacking duplicate redactors on repeated setup calls.
        if not any(isinstance(f, RedactingFilter) for f in handler.filters):
            handler.addFilter(redactor)

    # Also attach to the package logger for safety.
    pkg = logging.getLogger("signalpilot")
    if not any(isinstance(f, RedactingFilter) for f in pkg.filters):
        pkg.addFilter(redactor)
    # httpx logs full request URLs at INFO; those may include Telegram bot tokens.
    for name in ("httpx", "httpcore"):
        extra = logging.getLogger(name)
        if not any(isinstance(f, RedactingFilter) for f in extra.filters):
            extra.addFilter(redactor)
