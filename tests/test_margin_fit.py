"""Margin-fit clamping for competing signals."""

from __future__ import annotations

from signalpilot.risk.margin_fit import fit_sizing_to_free_margin
from signalpilot.risk.sizing import MarketLimits, SizingResult


def _sizing(qty: float, margin: float, entry: float = 100.0) -> SizingResult:
    notional = qty * entry
    risk = notional * 0.05
    return SizingResult(
        ok=True,
        quantity=qty,
        notional_usdt=notional,
        margin_usdt=margin,
        risk_usdt=risk,
        entry=entry,
        leverage=3,
    )


def test_clamps_ten_margin_to_seven_free() -> None:
    res, reason = fit_sizing_to_free_margin(
        _sizing(1.0, 10.0),
        free_usdt=7.0,
        limits=MarketLimits(min_amount=0.01, amount_step=0.01),
    )
    assert reason is None
    assert res is not None
    assert res.margin_usdt is not None
    assert res.margin_usdt <= 7.0 + 1e-9
    assert res.quantity is not None and res.quantity < 1.0


def test_rejects_when_min_lot_exceeds_free() -> None:
    res, reason = fit_sizing_to_free_margin(
        _sizing(2.0, 20.0),
        free_usdt=3.0,
        limits=MarketLimits(min_amount=1.0, amount_step=0.1),
    )
    assert res is None
    assert reason == "insufficient_free_margin"


def test_never_increases_size() -> None:
    original = _sizing(0.5, 5.0)
    res, reason = fit_sizing_to_free_margin(
        original, free_usdt=50.0, limits=MarketLimits(amount_step=0.01)
    )
    assert reason is None
    assert res is not None
    assert res.quantity == original.quantity


def test_proportional_risk_shrink() -> None:
    original = _sizing(2.0, 20.0)
    res, reason = fit_sizing_to_free_margin(
        original,
        free_usdt=10.0,
        limits=MarketLimits(amount_step=0.01, min_amount=0.01),
    )
    assert reason is None
    assert res is not None
    assert res.risk_usdt is not None and original.risk_usdt is not None
    assert res.risk_usdt < original.risk_usdt
