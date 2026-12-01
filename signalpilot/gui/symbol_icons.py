"""Resolve a trading symbol to a locally vendored circular crypto icon."""

from __future__ import annotations

import re
from pathlib import Path

ICONS_DIR = Path(__file__).resolve().parent / "static" / "icons" / "crypto"
STATIC_PREFIX = "/static/icons/crypto"
GENERIC_SLUG = "generic"

# Well-known ticker synonyms only — never invent a price or identity.
_ALIASES = {
    "xbt": "btc",
    "xdg": "doge",
    "miota": "iota",
    "iota": "iota",
    "pol": "matic",
    "wbtc": "btc",
    "weth": "eth",
    "steth": "eth",
}

_QUOTE_SUFFIXES = (
    "USDT",
    "USDC",
    "BUSD",
    "FDUSD",
    "TUSD",
    "DAI",
    "USD",
    "EUR",
    "BTC",
    "ETH",
    "BNB",
    "PERP",
)

_SAFE_SLUG = re.compile(r"^[a-z0-9]+$")
_LEADING_LEVERAGE_PREFIX = re.compile(r"^(?:\d+|K)", re.IGNORECASE)


def base_asset(symbol: str | None) -> str | None:
    """Extract the base asset ticker from a unified or venue symbol."""
    if not symbol:
        return None
    text = str(symbol).strip().upper()
    if not text:
        return None
    if ":" in text:
        text = text.split(":", 1)[0]
    for sep in ("/", "-", "_"):
        if sep in text:
            text = text.split(sep, 1)[0]
            break
    else:
        for quote in _QUOTE_SUFFIXES:
            if text.endswith(quote) and len(text) > len(quote):
                text = text[: -len(quote)]
                break
    text = _LEADING_LEVERAGE_PREFIX.sub("", text)
    text = re.sub(r"[^A-Z0-9]", "", text)
    return text.lower() or None


def _icon_exists(slug: str) -> bool:
    return _SAFE_SLUG.fullmatch(slug) is not None and (ICONS_DIR / f"{slug}.svg").is_file()


def icon_slug(symbol: str | None) -> str:
    """Return the local SVG stem, or ``generic`` when no icon is vendored."""
    asset = base_asset(symbol)
    if not asset:
        return GENERIC_SLUG
    candidates = [asset]
    alias = _ALIASES.get(asset)
    if alias and alias not in candidates:
        candidates.append(alias)
    for slug in candidates:
        if _icon_exists(slug):
            return slug
    return GENERIC_SLUG


def icon_url(symbol: str | None) -> str:
    return f"{STATIC_PREFIX}/{icon_slug(symbol)}.svg"


def has_vendored_icon(symbol: str | None) -> bool:
    return icon_slug(symbol) != GENERIC_SLUG
