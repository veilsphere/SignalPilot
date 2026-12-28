"""Operator symbol denylist: targeted blocks for new entries.

Matching uses the same venue-style symbol form as the rest of SignalPilot
(``signal_to_ccxt_symbol``), so ``BTC/USDT``, ``btcusdt``, ``BTC-USDT``,
and ``BTC/USDT:USDT`` are treated as one symbol.

This is an explicit operator choice, not a local quality filter. It still
applies when follow-API mode skips other metadata gates. It does not close
positions that are already open.
"""

from __future__ import annotations

from collections.abc import Iterable


def _signal_to_ccxt_symbol(symbol: str | None) -> str | None:
    # Lazy import: execution.manager -> risk.sizing -> signals.models ->
    # signals.filters -> this module.
    from signalpilot.execution.manager import signal_to_ccxt_symbol

    return signal_to_ccxt_symbol(symbol)


# Stored on processed_signals and shown as skip_reason_symbol_denied.
SKIP_REASON = "symbol_denied"

_SEPARATORS = (",", ";", "\n", "\r")


def compact_symbol_key(symbol: str | None) -> str | None:
    """Return a comparison key (``BTCUSDT``) or ``None`` if the value is empty."""
    if symbol is None:
        return None
    text = str(symbol).strip().upper()
    if not text:
        return None
    if ":" in text:
        text = text.split(":", 1)[0]
    for sep in ("-", "_", " "):
        text = text.replace(sep, "/")
    while "//" in text:
        text = text.replace("//", "/")
    text = text.strip("/")
    if not text:
        return None
    if "/" not in text:
        converted = _signal_to_ccxt_symbol(text)
        if converted:
            text = converted
    return text.replace("/", "") or None


def display_symbol(symbol: str | None) -> str | None:
    """Canonical stored form (``BTC/USDT`` when the quote is known)."""
    key = compact_symbol_key(symbol)
    if not key:
        return None
    return _signal_to_ccxt_symbol(key) or key


def parse_symbol_list(raw: str | Iterable[str] | None) -> list[str]:
    """Parse one or several symbols; normalize, de-duplicate, drop blanks."""
    if raw is None:
        return []
    if isinstance(raw, str):
        text = raw
        for sep in _SEPARATORS:
            text = text.replace(sep, ",")
        chunks = text.split(",")
    else:
        chunks = [str(item) for item in raw]

    out: list[str] = []
    seen: set[str] = set()
    for chunk in chunks:
        chunk = chunk.strip()
        if not chunk:
            continue
        tokens = [chunk] if any(ch in chunk for ch in "/-_") else chunk.split()
        for token in tokens:
            display = display_symbol(token)
            if not display:
                continue
            key = compact_symbol_key(display)
            if not key or key in seen:
                continue
            seen.add(key)
            out.append(display)
    return out


def is_symbol_denied(
    symbol: str | None,
    denylist: Iterable[str] | None,
) -> bool:
    """True when ``symbol`` matches an entry on the operator denylist."""
    if not denylist:
        return False
    key = compact_symbol_key(symbol)
    if not key:
        return False
    denied = {compact_symbol_key(item) for item in denylist}
    denied.discard(None)
    return key in denied


def denied_symbol_reason(
    symbol: str | None,
    denylist: Iterable[str] | None,
) -> str | None:
    """Return ``symbol_denied`` when the symbol is banned, else ``None``."""
    if is_symbol_denied(symbol, denylist):
        return SKIP_REASON
    return None


def add_symbols(existing: Iterable[str] | None, raw: str | Iterable[str] | None) -> list[str]:
    """Return ``existing`` plus newly parsed symbols, de-duplicated."""
    return parse_symbol_list(list(existing or []) + parse_symbol_list(raw))


def remove_symbols(existing: Iterable[str] | None, raw: str | Iterable[str] | None) -> list[str]:
    """Drop any existing entry whose compact key matches a parsed symbol."""
    drop = {compact_symbol_key(item) for item in parse_symbol_list(raw)}
    drop.discard(None)
    if not drop:
        return parse_symbol_list(existing)
    kept: list[str] = []
    for item in parse_symbol_list(existing):
        key = compact_symbol_key(item)
        if key and key not in drop:
            kept.append(item)
    return kept
