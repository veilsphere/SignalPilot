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
    # Skipped wrong-side TP must not eat qty — survivor covers the position.
    assert abs(plan.take_profits[0].qty - 3.0) < 1e-9
    assert plan.stop is not None
    assert plan.tp_reject == "tp_wrong_side"


def test_first_heavy_single_tp_is_full_qty() -> None:
    plan = plan_protective_orders(
        side="long",
        position_qty=2.0,
        entry_avg=100.0,
        stop_raw=95.0,
        tp_prices=[110.0],
        info=MarketInfo(
            symbol="X",
            base="X",
            quote="USDT",
            amount_increment="0.1",
            price_increment="0.01",
            min_amount=0.1,
        ),
        tp_split="first_heavy",
        tp_custom=None,
    )
    assert len(plan.take_profits) == 1
    assert plan.take_profits[0].qty == 2.0


def test_custom_portions_length_mismatch_falls_back_to_even() -> None:
    plan = plan_protective_orders(
        side="long",
        position_qty=3.0,
        entry_avg=100.0,
        stop_raw=95.0,
        tp_prices=[110.0],  # one TP vs 3-way custom
        info=MarketInfo(
            symbol="X",
            base="X",
            quote="USDT",
            amount_increment="0.1",
            price_increment="0.01",
            min_amount=0.1,
        ),
        tp_split="custom",
        tp_custom=[0.5, 0.25, 0.25],
    )
    assert plan.stop is not None
    assert len(plan.take_profits) == 1
    assert abs(plan.take_profits[0].qty - 3.0) < 1e-9


def test_single_tp_gets_full_qty() -> None:
    plan = plan_protective_orders(
        side="long",
        position_qty=2.0,
        entry_avg=100.0,
        stop_raw=95.0,
        tp_prices=[110.0],
        info=MarketInfo(
            symbol="X",
            base="X",
            quote="USDT",
            amount_increment="0.1",
            price_increment="0.01",
            min_amount=0.1,
        ),
        tp_split="even",
        tp_custom=None,
    )
    assert len(plan.take_profits) == 1
    assert plan.take_profits[0].qty == 2.0
    assert plan.take_profits[0].leg_index == 1
    assert plan.stop is not None


def test_equal_tp_prices_merge_summed_qty() -> None:
    plan = plan_protective_orders(
        side="long",
        position_qty=3.0,
        entry_avg=100.0,
        stop_raw=95.0,
        tp_prices=[110.0, 110.0, 120.0],
        info=MarketInfo(
            symbol="X",
            base="X",
            quote="USDT",
            amount_increment="0.1",
            price_increment="0.01",
            min_amount=0.1,
        ),
        tp_split="even",
        tp_custom=None,
    )
    assert len(plan.take_profits) == 2
    assert plan.take_profits[0].price == 110.0
    assert abs(plan.take_profits[0].qty - 2.0) < 1e-9  # 1/3+1/3
    assert plan.take_profits[1].price == 120.0
    assert abs(plan.take_profits[1].qty - 1.0) < 1e-9
    prices = [tp.price for tp in plan.take_profits]
    assert len(prices) == len(set(prices))


def test_equal_after_tick_snap_merges() -> None:
    plan = plan_protective_orders(
        side="long",
        position_qty=2.0,
        entry_avg=100.0,
        stop_raw=95.0,
        tp_prices=[110.04, 110.06],
        info=MarketInfo(
            symbol="X",
            base="X",
            quote="USDT",
            amount_increment="0.1",
            price_increment="0.1",
            min_amount=0.1,
        ),
        tp_split="even",
        tp_custom=None,
    )
    assert len(plan.take_profits) == 1
    assert abs(plan.take_profits[0].qty - 2.0) < 1e-9


def test_unordered_tps_sorted_by_profit_distance() -> None:
    plan = plan_protective_orders(
        side="long",
        position_qty=3.0,
        entry_avg=100.0,
        stop_raw=95.0,
        tp_prices=[130.0, 110.0, 120.0],
        info=MarketInfo(
            symbol="X",
            base="X",
            quote="USDT",
            amount_increment="0.1",
            price_increment="0.01",
            min_amount=0.1,
        ),
        tp_split="even",
        tp_custom=None,
    )
    assert [tp.price for tp in plan.take_profits] == [110.0, 120.0, 130.0]
    assert plan.take_profits[0].leg_index == 2  # original payload index of 110


def test_short_unordered_tps_sorted_toward_profit() -> None:
    plan = plan_protective_orders(
        side="short",
        position_qty=3.0,
        entry_avg=100.0,
        stop_raw=105.0,
        tp_prices=[70.0, 90.0, 80.0],
        info=MarketInfo(
            symbol="X",
            base="X",
            quote="USDT",
            amount_increment="0.1",
            price_increment="0.01",
            min_amount=0.1,
        ),
        tp_split="even",
        tp_custom=None,
    )
    assert [tp.price for tp in plan.take_profits] == [90.0, 80.0, 70.0]


def test_four_tps_supported() -> None:
    plan = plan_protective_orders(
        side="long",
        position_qty=4.0,
        entry_avg=100.0,
        stop_raw=95.0,
        tp_prices=[110.0, 120.0, 130.0, 140.0],
        info=MarketInfo(
            symbol="X",
            base="X",
            quote="USDT",
            amount_increment="0.1",
            price_increment="0.01",
            min_amount=0.1,
        ),
        tp_split="even",
        tp_custom=None,
    )
    assert len(plan.take_profits) == 4
    assert abs(sum(tp.qty for tp in plan.take_profits) - 4.0) < 1e-9
