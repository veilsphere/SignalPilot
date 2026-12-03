"""Plan protective SL/TP legs with snap and side validation (fail closed)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from signalpilot.exchange.adapter import MarketInfo
from signalpilot.exchange.precision import (
    market_amount_step,
    market_price_step,
    price_snap_mode,
    snap_amount_for_market,
    snap_to_increment,
)


def _ceil_to_step(qty: float, step: Any, fallback: float) -> float:
    """Smallest step multiple >= qty, ignoring float noise (3.0000000001 -> 3)."""
    nearest = snap_to_increment(qty, step, mode="nearest")
    if nearest is not None and abs(float(nearest) - qty) <= 1e-9 * max(1.0, abs(qty)):
        return max(float(nearest), fallback)
    up = snap_to_increment(qty, step, mode="ceil")
    return float(up) if up is not None else fallback


def _tp_portions(n: int, split: str, custom: list[float] | None) -> list[float]:
    """Split position qty across N TP prices using *config* ``tp.split``.

    Payload ``portion`` fields from MTB are intentionally ignored: they may not
    sum to 1.0 (legacy ladders used [1.0, 0.33, 0.33]) and the publisher no
    longer recalculates them in legacy_single_tp mode. Local config owns sizing.
    """
    if n <= 0:
        return []
    if split == "custom" and custom:
        if abs(sum(custom) - 1.0) <= 1e-9 and len(custom) == n:
            return list(custom)
        # MTB may send 1/2/4+ TPs against a 3-way custom config — fall back to
        # even so SL/TP placement still runs (never raise out of the planner).
        return [1.0 / n] * n
    if split == "first_heavy":
        if n == 1:
            return [1.0]
        first = 0.5
        rest = (1.0 - first) / (n - 1)
        return [first] + [rest] * (n - 1)
    return [1.0 / n] * n


def _tp_profit_distance(side: str, entry: float, tp_px: float) -> float:
    """Distance from entry toward profit (positive when TP is on the correct side)."""
    if side == "long":
        return tp_px - entry
    if side == "short":
        return entry - tp_px
    return 0.0


def _merge_equal_tp_slices(
    slices: list[tuple[int, float, float]],
) -> list[tuple[int, float, float]]:
    """Collapse identical snapped prices into one order; sum qtys, keep min leg index."""
    if not slices:
        return []
    out: list[list[float]] = [[float(slices[0][0]), slices[0][1], slices[0][2]]]
    for leg_i, qty, px in slices[1:]:
        prev = out[-1]
        if abs(prev[2] - px) <= 1e-12 * max(1.0, abs(px)):
            prev[0] = min(prev[0], float(leg_i))
            prev[1] += qty
        else:
            out.append([float(leg_i), qty, px])
    return [(int(leg), qty, px) for leg, qty, px in out]


@dataclass(frozen=True)
class PlannedStop:
    qty: float
    price: float


@dataclass(frozen=True)
class PlannedTakeProfit:
    leg_index: int
    qty: float
    price: float


@dataclass(frozen=True)
class ProtectivePlan:
    stop: PlannedStop | None
    stop_reject: str | None
    take_profits: list[PlannedTakeProfit]
    tp_reject: str | None


def _snap_price_strict(
    price: float,
    info: MarketInfo | None,
    *,
    side: str,
    kind: Literal["stop", "take_profit"],
) -> tuple[bool, float | None, str | None]:
    if info is None:
        return True, float(price), None
    step = market_price_step(info)
    if step is None:
        return True, float(price), None
    mode = price_snap_mode(side, kind)
    snapped = snap_to_increment(price, step, mode=mode)
    if snapped is None:
        return False, None, "price_snap_failed"
    return True, float(snapped), None


def _stop_on_correct_side(side: str, entry: float, stop_px: float) -> bool:
    if side == "long":
        return stop_px < entry
    if side == "short":
        return stop_px > entry
    return False


def _tp_on_correct_side(side: str, entry: float, tp_px: float) -> bool:
    if side == "long":
        return tp_px > entry
    if side == "short":
        return tp_px < entry
    return False


def plan_protective_orders(
    *,
    side: str,
    position_qty: float,
    entry_avg: float,
    stop_raw: float | None,
    tp_prices: list[float],
    info: MarketInfo | None,
    tp_split: str,
    tp_custom: list[float] | None,
    stop_cover_full: bool = False,
) -> ProtectivePlan:
    """``stop_cover_full``: round the stop size UP to the lot step (reduce-only venues),
    so step rounding can never leave part of the position without a stop."""
    stop_out: PlannedStop | None = None
    stop_reject: str | None = None

    stop_qty = position_qty
    if info is not None:
        qsnap = snap_amount_for_market(position_qty, info)
        if not qsnap.ok or qsnap.amount is None:
            stop_reject = qsnap.reject_reason or "stop_qty_snap_failed"
        else:
            stop_qty = qsnap.amount
            if stop_cover_full and stop_qty < position_qty:
                stop_qty = _ceil_to_step(position_qty, market_amount_step(info), stop_qty)

    if stop_raw is not None and stop_reject is None:
        ok, stop_px, reason = _snap_price_strict(
            float(stop_raw), info, side=side, kind="stop"
        )
        if not ok or stop_px is None:
            stop_reject = reason or "stop_price_snap_failed"
        elif not _stop_on_correct_side(side, entry_avg, stop_px):
            stop_reject = "stop_wrong_side"
        else:
            stop_out = PlannedStop(qty=stop_qty, price=stop_px)

    min_amt = float(getattr(info, "min_amount", 0.0) or 0.0) if info else 0.0
    one_lot = min_amt > 0 and abs(position_qty - min_amt) < 1e-12

    tps: list[PlannedTakeProfit] = []
    tp_reject: str | None = None

    if not tp_prices:
        return ProtectivePlan(
            stop=stop_out, stop_reject=stop_reject, take_profits=[], tp_reject=None
        )

    # Snap + side-check using payload prices as given (never recompute/halve levels).
    snapped: list[tuple[int, float]] = []
    for i, tp_price in enumerate(tp_prices):
        ok, tp_px, reason = _snap_price_strict(
            float(tp_price), info, side=side, kind="take_profit"
        )
        if not ok or tp_px is None:
            tp_reject = reason or "tp_price_snap_failed"
            continue
        if not _tp_on_correct_side(side, entry_avg, tp_px):
            tp_reject = "tp_wrong_side"
            continue
        snapped.append((i + 1, tp_px))

    # Nearest-to-furthest in the profit direction (unordered payloads).
    snapped.sort(key=lambda t: (_tp_profit_distance(side, entry_avg, t[1]), t[0]))

    portions = _tp_portions(len(snapped), tp_split, tp_custom)
    sized: list[tuple[int, float, float]] = []
    remaining = position_qty
    for i, ((leg_index, tp_px), portion) in enumerate(zip(snapped, portions, strict=False)):
        tp_qty = position_qty * portion if i < len(portions) - 1 else remaining
        remaining = max(0.0, remaining - tp_qty)
        if tp_qty <= 0:
            continue
        if info is not None:
            asnap = snap_amount_for_market(tp_qty, info)
            if not asnap.ok or asnap.amount is None:
                if one_lot or (min_amt > 0 and tp_qty < min_amt):
                    continue
                tp_reject = asnap.reject_reason or "tp_qty_snap_failed"
                continue
            tp_qty = asnap.amount
        if min_amt > 0 and tp_qty < min_amt:
            continue
        sized.append((leg_index, tp_qty, tp_px))

    # Equal prices (or equal after tick snap) → one order with summed qty.
    valid_slices = _merge_equal_tp_slices(sized)

    # Collapse to one full-qty TP only when the position is a single lot,
    # or every split slice was below min size (valid_slices empty).
    collapse_to_single = one_lot or (len(snapped) > 1 and not valid_slices and min_amt > 0)
    if collapse_to_single:
        # Single full-qty TP at the nearest correct-side price (after sort).
        for leg_index, tp_px in snapped:
            full_qty = stop_qty
            if info is not None:
                fsnap = snap_amount_for_market(position_qty, info)
                if fsnap.ok and fsnap.amount is not None:
                    full_qty = fsnap.amount
            tps = [PlannedTakeProfit(leg_index=leg_index, qty=full_qty, price=tp_px)]
            break
        if not tps and not tp_reject:
            tp_reject = "tp_no_valid_single_lot"
    else:
        allocated = 0.0
        for leg_index, tp_qty, tp_px in valid_slices:
            if allocated + tp_qty > position_qty + 1e-12:
                tp_qty = max(0.0, position_qty - allocated)
            if tp_qty <= 0:
                continue
            tps.append(PlannedTakeProfit(leg_index=leg_index, qty=tp_qty, price=tp_px))
            allocated += tp_qty

    return ProtectivePlan(
        stop=stop_out,
        stop_reject=stop_reject,
        take_profits=tps,
        tp_reject=tp_reject,
    )


def floor_to_lot(qty: float, info: MarketInfo | None) -> float:
    """Largest lot-step multiple <= qty (ignoring float noise). Never rounds up."""
    if info is None:
        return qty
    step = market_amount_step(info)
    nearest = snap_to_increment(qty, step, mode="nearest")
    if nearest is None:
        return qty
    if abs(float(nearest) - qty) <= 1e-9 * max(1.0, abs(qty)):
        return float(nearest)
    down = snap_to_increment(qty, step, mode="floor")
    return float(down) if down is not None else 0.0


def stop_cover_qty(qty: float, info: MarketInfo | None) -> float:
    """Stop size that fully covers ``qty`` on a reduce-only venue (rounded UP to the lot step)."""
    if info is None or qty <= 0:
        return qty
    snap = snap_amount_for_market(qty, info)
    if not snap.ok or snap.amount is None:
        return qty
    if snap.amount < qty:
        return _ceil_to_step(qty, market_amount_step(info), snap.amount)
    return snap.amount


def plan_tp_resize(
    existing: list[tuple[int, float, float]],
    new_qty: float,
    info: MarketInfo | None,
) -> list[PlannedTakeProfit]:
    """Re-split the remaining TP ladder over ``new_qty`` (after a partial reduce).

    ``existing`` is ``(leg_index, qty, price)`` of the TPs still open. Sizes keep their
    proportions, are floored to the lot step (never above ``new_qty`` in total), slices
    below the minimum size are dropped, and the rounding remainder goes to the last
    kept slice. Returns ``[]`` when nothing needs to change.
    """
    ladder = sorted(((i, float(q), float(px)) for i, q, px in existing if q > 0), key=lambda t: t[0])
    total = sum(q for _, q, _ in ladder)
    if not ladder or new_qty <= 0 or total <= new_qty * (1 + 1e-9):
        return []
    min_amt = float(getattr(info, "min_amount", 0.0) or 0.0) if info else 0.0

    def floor_q(q: float) -> float:
        return floor_to_lot(q, info)

    kept: list[list[float]] = []  # [leg_index, qty, price]
    for i, q, px in ladder:
        raw = q * new_qty / total
        fq = floor_q(raw)
        if fq <= 0 or (min_amt > 0 and fq < min_amt):
            continue
        kept.append([float(i), fq, px])
    if not kept:
        fq = floor_q(new_qty)
        if fq <= 0 or (min_amt > 0 and fq < min_amt):
            return []
        i, _q, px = ladder[0]
        kept = [[float(i), fq, px]]
    left = new_qty - sum(k[1] for k in kept)
    extra = floor_q(left) if left > 0 else 0.0
    if extra > 0:
        kept[-1][1] += extra
    return [PlannedTakeProfit(leg_index=int(k[0]), qty=k[1], price=k[2]) for k in kept]


def amount_step_required(info: MarketInfo | None) -> Any:
    return market_amount_step(info)