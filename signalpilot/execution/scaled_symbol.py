"""Translate signal prices/symbols for venue-only scaled contracts (e.g. 1000BONK/USDT)."""

from __future__ import annotations

import logging
import math
from typing import Any

from signalpilot.signals.models import EntryZone, NormalizedSignal

logger = logging.getLogger(__name__)

_logged_signal_ids: set[str] = set()


def _scale_price(value: float | None, factor: float) -> float | None:
    if value is None:
        return None
    if not math.isfinite(value):
        return value
    return float(value) * factor


def scale_signal(
    signal: NormalizedSignal, *, venue_symbol: str, factor: float
) -> NormalizedSignal:
    """Return a copy with ``symbol=venue_symbol`` and price fields multiplied by ``factor``."""
    if factor <= 0 or not math.isfinite(factor):
        return signal
    entry_zone = signal.entry_zone
    scaled_zone = None
    if entry_zone is not None:
        scaled_zone = EntryZone(
            low=_scale_price(entry_zone.low, factor) or entry_zone.low,
            high=_scale_price(entry_zone.high, factor) or entry_zone.high,
        )
    entries = (
        [_scale_price(p, factor) or p for p in signal.entries] if signal.entries else None
    )
    tps = [
        tp.model_copy(update={"price": _scale_price(tp.price, factor) or tp.price})
        for tp in signal.tps
    ]
    close_price = _scale_price(signal.close_price, factor)
    return signal.model_copy(
        update={
            "symbol": venue_symbol,
            "entry": _scale_price(signal.entry, factor),
            "entry_zone": scaled_zone,
            "entries": entries,
            "sl": _scale_price(signal.sl, factor),
            "initial_sl": _scale_price(signal.initial_sl, factor),
            "tps": tps,
            "close_price": close_price,
        }
    )


def venue_signal(manager_or_adapter: Any, signal: NormalizedSignal) -> NormalizedSignal:
    """Scale ``signal`` when the adapter exposes a scaled-only contract mapping."""
    from signalpilot.execution.manager import signal_to_ccxt_symbol

    adapter = getattr(manager_or_adapter, "adapter", manager_or_adapter)
    sym = signal_to_ccxt_symbol(signal.symbol)
    if not sym:
        return signal
    scaled_for = getattr(adapter, "scaled_contract_for", None)
    if not callable(scaled_for):
        return signal
    try:
        markets = adapter.load_markets()
    except Exception:
        markets = {}
    if sym in markets:
        return signal
    mapping = scaled_for(sym)
    if mapping is None:
        return signal
    venue_sym, factor = mapping
    if not venue_sym or factor <= 0 or not math.isfinite(factor):
        return signal
    out = scale_signal(signal, venue_symbol=venue_sym, factor=factor)
    sid = signal.id
    if sid not in _logged_signal_ids:
        _logged_signal_ids.add(sid)
        logger.info("scaled contract %s -> %s x%g", sym, venue_sym, factor)
    return out