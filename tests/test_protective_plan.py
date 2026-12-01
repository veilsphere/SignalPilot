"""Protective order planning (snap fail-closed, 1-lot TP)."""

from __future__ import annotations

from signalpilot.exchange.adapter import MarketInfo
from signalpilot.execution.protective_plan import plan_protective_orders


def _info() -> MarketInfo:
    return MarketInfo(
        symbol="BTC/USDT:USDT",
        base="BTC",
        quote="USDT",
        amount_increment="0.001",
        price_increment="0.1",
        min_amount=0.001,
    )


def test_one_lot_three_tps_single_full_tp() -> None:
    info = _info()
    plan = plan_protective_orders(
        side="long",
        position_qty=0.001,
        entry_avg=100.0,
        stop_raw=95.0,
        tp_prices=[110.0, 120.0, 130.0],
        info=info,
        tp_split="equal",
        tp_custom=None,
    )
    assert plan.stop is not None
    assert len(plan.take_profits) == 1
    assert plan.take_profits[0].qty == 0.001


def test_wrong_side_stop_not_planned() -> None:
    plan = plan_protective_orders(
        side="long",
        position_qty=1.0,
        entry_avg=100.0,
        stop_raw=105.0,
        tp_prices=[],
        info=_info(),
        tp_split="equal",
        tp_custom=None,
    )
    assert plan.stop is None
    assert plan.stop_reject == "stop_wrong_side"


def test_large_qty_still_splits() -> None:
    plan = plan_protective_orders(
        side="long",
        position_qty=3.0,
        entry_avg=100.0,
        stop_raw=95.0,
        tp_prices=[110.0, 120.0],
        info=MarketInfo(
            symbol="X",
            base="X",
            quote="USDT",
            amount_increment="0.1",
            price_increment="0.01",
            min_amount=0.1,
        ),
        tp_split="equal",
        tp_custom=None,
    )
    assert len(plan.take_profits) == 2
    total = sum(tp.qty for tp in plan.take_profits)
    assert total <= 3.0 + 1e-9


def test_snap_failure_no_unsafe_raw_price() -> None:
    plan = plan_protective_orders(
        side="long",
        position_qty=1.0,
        entry_avg=100.0,
        stop_raw=95.0,
        tp_prices=[110.3333333],
        info=MarketInfo(
            symbol="X",
            base="X",
            quote="USDT",
            price_increment="0.01",
            amount_increment="0.01",
            min_amount=0.01,
        ),
        tp_split="equal",
        tp_custom=None,
    )
    assert plan.take_profits
    assert plan.take_profits[0].price != 110.3333333


def test_large_qty_keeps_valid_tps_if_one_wrong_side() -> None:
    plan = plan_protective_orders(
        side="long",
        position_qty=3.0,
        entry_avg=100.0,
        stop_raw=95.0,
        tp_prices=[110.0, 90.0],
        info=MarketInfo(
            symbol="X",
            base="X",
            quote="USDT",
            amount_increment="0.1",
            price_increment="0.01",
            min_amount=0.1,
        ),
        tp_split="equal",
        tp_custom=None,
    )
    assert len(plan.take_profits) == 1
    assert plan.take_profits[0].price == 110.0
    assert plan.take_profits[0].qty >= 0.1
    assert plan.stop is not None
