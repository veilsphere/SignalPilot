"""Shrink a legal size to fit available quote margin (never size up)."""

from __future__ import annotations

from signalpilot.risk.sizing import MarketLimits, SizingResult, floor_to_step


def fit_sizing_to_free_margin(
    sizing: SizingResult,
    *,
    free_usdt: float,
    limits: MarketLimits | None,
) -> tuple[SizingResult | None, str | None]:
    """Return clamped sizing or (None, reject_reason)."""
    needed = sizing.margin_usdt
    if needed is None:
        return sizing, None
    if needed <= free_usdt + 1e-9:
        return sizing, None
    if (
        sizing.quantity is None
        or sizing.quantity <= 0
        or needed <= 0
        or sizing.notional_usdt is None
        or sizing.risk_usdt is None
    ):
        return None, "insufficient_free_margin"

    scale = free_usdt / needed
    if scale >= 1.0 - 1e-12:
        return sizing, None
    raw_qty = sizing.quantity * scale
    step = None
    if limits is not None:
        step = limits.amount_increment or limits.amount_step
        if step not in (None, ""):
            try:
                step = float(step)
            except (TypeError, ValueError):
                step = None
    qty = floor_to_step(raw_qty, float(step) if step else None)
    if qty <= 0:
        return None, "insufficient_free_margin"
    if limits is not None:
        if limits.min_amount and qty < limits.min_amount:
            return None, "insufficient_free_margin"
        if sizing.entry and limits.min_cost and qty * sizing.entry < limits.min_cost:
            return None, "insufficient_free_margin"

    ratio = qty / sizing.quantity
    notional = sizing.notional_usdt * ratio
    margin = needed * ratio
    risk_usdt = sizing.risk_usdt * ratio
    return (
        SizingResult(
            **{
                **sizing.__dict__,
                "ok": True,
                "quantity": qty,
                "notional_usdt": notional,
                "margin_usdt": margin,
                "risk_usdt": risk_usdt,
                "risk_clamped": True,
                "reject_reason": None,
            }
        ),
        None,
    )
