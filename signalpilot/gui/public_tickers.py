"""Public (no-auth) header tickers. Never invent a price; dash on failure."""

from __future__ import annotations

import threading
import time
from typing import Any

import httpx

HEADER_SYMBOLS: tuple[tuple[str, str], ...] = (
    ("BTC/USDT", "BTC-USDT"),
    ("ETH/USDT", "ETH-USDT"),
    ("BNB/USDT", "BNB-USDT"),
)
_KUCOIN_ALL = "https://api.kucoin.com/api/v1/market/allTickers"
# allTickers is a heavy public endpoint on the same IP as the trader: refresh at
# most every 30s across all browser tabs, and back off for 2 minutes on failure.
_CACHE_TTL = 30.0
_FAILURE_TTL = 120.0
_cache: tuple[float, list[dict[str, Any]], float] | None = None
_lock = threading.Lock()


def _empty() -> list[dict[str, Any]]:
    return [
        {"symbol": display, "last": None, "change_pct": None, "ok": False}
        for display, _ in HEADER_SYMBOLS
    ]


def fetch_header_tickers(*, force: bool = False) -> list[dict[str, Any]]:
    global _cache
    with _lock:  # one in-flight refresh; concurrent requests reuse its result
        now = time.monotonic()
        if (
            _cache is not None
            and (now - _cache[0]) < _cache[2]
            and not (force and _cache[2] == _CACHE_TTL)
        ):
            return _cache[1]
        out, ttl = _fetch()
        _cache = (now, out, ttl)
        return out


def _fetch() -> tuple[list[dict[str, Any]], float]:
    try:
        with httpx.Client(timeout=2.5) as client:
            resp = client.get(_KUCOIN_ALL)
            resp.raise_for_status()
            payload = resp.json()
        rows = (payload.get("data") or {}).get("ticker") or []
        by_sym = {str(row.get("symbol")): row for row in rows if isinstance(row, dict)}
        out: list[dict[str, Any]] = []
        for display, venue in HEADER_SYMBOLS:
            row = by_sym.get(venue) or {}
            last_raw = row.get("last")
            change_raw = row.get("changeRate")
            try:
                last = float(last_raw) if last_raw not in (None, "") else None
            except (TypeError, ValueError):
                last = None
            try:
                change_pct = float(change_raw) * 100.0 if change_raw not in (None, "") else None
            except (TypeError, ValueError):
                change_pct = None
            out.append(
                {
                    "symbol": display,
                    "last": last,
                    "change_pct": change_pct,
                    "ok": last is not None,
                }
            )
        if not any(item["ok"] for item in out):
            return _empty(), _FAILURE_TTL
        return out, _CACHE_TTL
    except Exception:  # noqa: BLE001 — public probe; keep dashes
        return _empty(), _FAILURE_TTL


def format_last(last: float | None) -> str:
    if last is None:
        return "—"
    if last >= 1000:
        return f"{last:,.2f}"
    if last >= 1:
        return f"{last:,.4f}"
    return f"{last:.6f}"


def format_change(change_pct: float | None) -> str:
    if change_pct is None:
        return ""
    sign = "+" if change_pct > 0 else ""
    return f"{sign}{change_pct:.2f}%"
