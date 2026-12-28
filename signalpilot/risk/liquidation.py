"""Conservative isolated USDT-M liquidation estimate (no extra exchange calls).

Mark-price style approximation without funding. Used to fail closed when a stop
sits at or inside the estimated liquidation buffer.
"""

from __future__ import annotations

import math
from typing import Any, Literal

DEFAULT_MMR = 0.01
MIN_KNOWN_MMR = 0.004

_MMR_ATTRS = (
    "maintenance_margin_rate",
    "maintenanceMarginRate",
    "maintain_margin",
    "mmr",
)


def resolve_mmr(market_info: Any | None) -> float:
    """MMR from already-loaded market metadata, else conservative 1%."""
    if market_info is None:
        return DEFAULT_MMR
    for name in _MMR_ATTRS:
        raw = getattr(market_info, name, None)
        if raw is None and isinstance(market_info, dict):
            raw = market_info.get(name)
        if raw is None:
            continue
        try:
            mmr = float(raw)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(mmr) or mmr <= 0:
            continue
        return max(mmr, MIN_KNOWN_MMR)
    return DEFAULT_MMR


def round_trip_fee_frac(fee_pct_per_side: float) -> float:
    return 2.0 * (float(fee_pct_per_side) / 100.0)


def estimate_liquidation_price(
    *,
    entry: float,
    leverage: int,
    side: Literal["long", "short"],
    fee_pct_per_side: float,
    mmr: float | None = None,
) -> float | None:
    if entry <= 0 or leverage < 1:
        return None
    m = mmr if mmr is not None else DEFAULT_MMR
    if m <= 0 or m >= 1:
        return None
    L = float(leverage)
    fee_frac = round_trip_fee_frac(fee_pct_per_side)
    if side == "long":
        num = entry * (1.0 - 1.0 / L) + entry * fee_frac
        den = 1.0 - m
    elif side == "short":
        num = entry * (1.0 + 1.0 / L) - entry * fee_frac
        den = 1.0 + m
    else:
        return None
    if den <= 0:
        return None
    return num / den


def stop_clearance_fraction(fee_pct_per_side: float) -> float:
    return max(float(fee_pct_per_side), 0.05) / 100.0


def liquidation_distance_pct(
    *,
    entry: float,
    leverage: int,
    side: Literal["long", "short"],
    fee_pct_per_side: float,
    mmr: float | None = None,
) -> float | None:
    """Distance from entry to estimated liquidation, in percent of entry (always positive)."""
    liq = estimate_liquidation_price(
        entry=entry,
        leverage=leverage,
        side=side,
        fee_pct_per_side=fee_pct_per_side,
        mmr=mmr,
    )
    if liq is None or entry <= 0:
        return None
    if side == "long":
        return (entry - liq) / entry * 100.0
    return (liq - entry) / entry * 100.0


def stop_beyond_liquidation(
    *,
    entry: float,
    stop: float,
    leverage: int,
    side: Literal["long", "short"],
    fee_pct_per_side: float,
    mmr: float | None = None,
) -> bool:
    """True when the stop is at or inside the liquidation buffer (skip entry)."""
    liq = estimate_liquidation_price(
        entry=entry,
        leverage=leverage,
        side=side,
        fee_pct_per_side=fee_pct_per_side,
        mmr=mmr,
    )
    if liq is None or entry <= 0 or stop <= 0:
        return True
    clearance = entry * stop_clearance_fraction(fee_pct_per_side)
    if side == "long":
        min_stop = liq + clearance
        return stop <= min_stop + 1e-12
    max_stop = liq - clearance
    return stop >= max_stop - 1e-12


def applies_liquidation_guard(market_type: str, margin_mode: str) -> bool:
    return (
        str(market_type).strip().lower() == "usdt_swap"
        and str(margin_mode).strip().lower() == "isolated"
    )


def entry_blocked_by_liquidation(
    *,
    market_type: str,
    margin_mode: str,
    side: str,
    entry: float | None,
    stop: float | None,
    leverage: int,
    fee_pct_per_side: float,
    market_info: Any | None = None,
    min_liq_distance_pct: float | None = None,
) -> bool:
    if not applies_liquidation_guard(market_type, margin_mode):
        return False
    # Missing stop is handled by sizing (missing_sl); this gate must not invent one.
    if stop is None:
        return False
    if entry is None or side not in ("long", "short"):
        return True
    mmr = resolve_mmr(market_info)
    if stop_beyond_liquidation(
        entry=float(entry),
        stop=float(stop),
        leverage=int(leverage),
        side=side,  # type: ignore[arg-type]
        fee_pct_per_side=fee_pct_per_side,
        mmr=mmr,
    ):
        return True
    # Optional API floor: require estimated liq distance >= min_liq_distance_pct.
    if min_liq_distance_pct is not None:
        try:
            floor = float(min_liq_distance_pct)
        except (TypeError, ValueError):
            floor = 0.0
        if floor > 0:
            dist = liquidation_distance_pct(
                entry=float(entry),
                leverage=int(leverage),
                side=side,  # type: ignore[arg-type]
                fee_pct_per_side=fee_pct_per_side,
                mmr=mmr,
            )
            if dist is not None and dist + 1e-12 < floor:
                return True
    return False
