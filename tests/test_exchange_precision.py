"""Size and price increment snapping must never be mixed or flipped to the wrong side."""

from __future__ import annotations

from signalpilot.exchange.adapter import MarketInfo
from signalpilot.exchange.precision import (
    snap_amount_for_market,
    snap_base_amount,
    snap_market_price,
    snap_to_increment,
)

# Public KuCoin ETHFI-USDT increments verified 2026-12-01.
ETHFI = MarketInfo(
    symbol="ETHFI/USDT",
    base="ETHFI",
    quote="USDT",
    amount_increment="0.01",
    price_increment="0.0001",
    amount_step=0.01,
    price_step=0.0001,
    min_amount=1.0,
    min_cost=0.1,
)


def test_ethfi_qty_snaps_to_base_increment_only() -> None:
    snapped = snap_base_amount(19.214315, amount_step="0.01", min_amount="1")
    assert snapped.ok and snapped.amount == 19.21
    # Price tick must not be used as a size step.
    wrong = snap_to_increment(19.214315, "0.0001", mode="nearest")
    assert wrong is not None and float(wrong) != 19.21


def test_ethfi_below_base_min_fails_that_order_only() -> None:
    snapped = snap_base_amount(0.99, amount_step="0.01", min_amount="1")
    assert not snapped.ok and snapped.reject_reason == "below_min_amount"


def test_long_stop_and_target_do_not_cross_intended_level() -> None:
    # Long SL must stay at or below intended; long TP at or above.
    sl = snap_market_price(1.23456, price_step="0.0001", side="long", kind="stop")
    tp = snap_market_price(1.23456, price_step="0.0001", side="long", kind="take_profit")
    assert sl.ok and sl.price == 1.2345
    assert tp.ok and tp.price == 1.2346
    limit = snap_market_price(1.23456, price_step="0.0001", side="long", kind="limit_entry")
    assert limit.ok and limit.price == 1.2345


def test_short_stop_and_target_do_not_cross_intended_level() -> None:
    sl = snap_market_price(1.23456, price_step="0.0001", side="short", kind="stop")
    tp = snap_market_price(1.23456, price_step="0.0001", side="short", kind="take_profit")
    assert sl.ok and sl.price == 1.2346
    assert tp.ok and tp.price == 1.2345
    limit = snap_market_price(1.23456, price_step="0.0001", side="short", kind="limit_entry")
    assert limit.ok and limit.price == 1.2346


def test_exact_tick_is_unchanged() -> None:
    sl = snap_market_price(1.2345, price_step="0.0001", side="long", kind="stop")
    tp = snap_market_price(1.2345, price_step="0.0001", side="short", kind="take_profit")
    assert sl.price == 1.2345 and tp.price == 1.2345


def test_amount_helper_uses_market_size_step_not_price_tick() -> None:
    res = snap_amount_for_market(19.214315, ETHFI)
    assert res.ok and res.amount == 19.21
    # A price with the size step would be wrongly coarse (1.23); price tick keeps 1.2346/1.2345.
    px = snap_market_price(
        1.23456, price_step=ETHFI.price_increment, side="long", kind="take_profit"
    )
    assert px.price == 1.2346
