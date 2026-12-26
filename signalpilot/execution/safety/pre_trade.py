"""Pre-trade sanity checks (skip entry with alert; never send orders)."""

from __future__ import annotations

import math
import sqlite3
from typing import Any

from signalpilot.config import AppConfig
from signalpilot.execution.near_entry import adverse_tolerance_pct, entry_reference_price
from signalpilot.risk.portfolio_guards import stop_distance_max_pct
from signalpilot.risk.sizing import SizingResult
from signalpilot.signals.models import NormalizedSignal
from signalpilot.storage import db as storage


def _stop_price(signal: NormalizedSignal) -> float | None:
    raw = signal.initial_sl if signal.initial_sl is not None else signal.sl
    if raw is None or not math.isfinite(raw):
        return None
    return float(raw)


def _is_adverse(signal: NormalizedSignal, last: float, ref: float) -> bool:
    if signal.side == "long":
        return last > ref
    if signal.side == "short":
        return last < ref
    return False


def check_pre_trade(
    signal: NormalizedSignal,
    *,
    sizing: SizingResult,
    config: AppConfig,
    adapter: Any,
    conn: sqlite3.Connection,
    symbol: str,
    equity: float,
) -> str | None:
    """Return a machine skip reason code, or None when OK.

    Guards only ever apply to NEW entries. If a required input (price, free
    margin) cannot be fetched, skip the entry — never proceed blindly.
    """
    safety = config.safety
    if not safety.pre_trade_guard:
        return None
    entry = sizing.entry
    if entry is None or not math.isfinite(entry) or entry <= 0:
        return "no_entry"
    stop = _stop_price(signal)
    if stop is None:
        return "missing_sl"
    if signal.side == "long" and stop >= entry:
        return "invalid_stop"
    if signal.side == "short" and stop <= entry:
        return "invalid_stop"
    dist_pct = abs(entry - stop) / entry * 100.0
    max_dist = stop_distance_max_pct(
        config.risk,
        safety,
        signal,
        exchange_market_type=config.exchange.market_type,
    )
    if dist_pct < safety.stop_distance_min_pct or dist_pct > max_dist:
        return "invalid_stop"
    last: float | None = None
    try:
        tick = float(adapter.fetch_ticker(symbol).get("last") or 0.0)
        if tick > 0:
            last = tick
    except Exception:
        return "ticker_unavailable"
    if last is None:
        return "ticker_unavailable"
    follow_api = bool(
        getattr(config.signals, "follow_api", False)
        or getattr(config.signals, "follow_api_mode", False)
    )
    limit_rest = follow_api and str(config.entry.type).lower() == "limit"
    # Adverse deviation is measured vs the signal entry, not the live sizing price.
    signal_ref = entry_reference_price(signal) or entry
    if not limit_rest and _is_adverse(signal, last, signal_ref):
        adverse_pct = abs(last - signal_ref) / signal_ref * 100.0
        r_tol = adverse_tolerance_pct(
            signal,
            max_slippage_pct=config.entry.max_slippage_pct,
            max_adverse_r=config.entry.max_adverse_r,
        )
        cap = max(float(safety.max_entry_deviation_pct), r_tol)
        if adverse_pct > cap + 1e-12:
            return "max_entry_deviation"
    notional = float(sizing.notional_usdt or 0.0)
    open_notional = 0.0
    for row in storage.list_open_positions(conn):
        q = float(row.get("qty") or 0.0)
        px = float(row.get("entry_price") or entry)
        if q > 0:
            open_notional += q * px
    cap = equity * safety.max_total_notional_x_equity
    if open_notional + notional > cap + 1e-9:
        return "max_total_notional"
    lev = max(1, int(sizing.leverage or config.leverage))
    margin_need = notional / lev * 1.05
    from signalpilot.risk.settings import load_risk_settings

    settings = load_risk_settings()
    fee_buf = notional * (settings.fee_pct_per_side / 100.0) * 2
    margin_need += fee_buf
    fetch_avail = getattr(adapter, "fetch_available_quote", None)
    if callable(fetch_avail):
        try:
            free = float(fetch_avail("USDT"))
        except Exception:
            return "free_margin_unavailable"
        if not math.isfinite(free):
            return "free_margin_unavailable"
        if margin_need > free + 1e-9:
            return "insufficient_margin"
    return None
