"""Liquidation-aware entry guard (isolated USDT-M)."""

from __future__ import annotations

import pytest

from signalpilot.risk.liquidation import (
    DEFAULT_MMR,
    applies_liquidation_guard,
    entry_blocked_by_liquidation,
    estimate_liquidation_price,
    resolve_mmr,
    stop_beyond_liquidation,
)


def test_three_x_long_five_pct_stop_allowed() -> None:
    entry = 100.0
    assert not stop_beyond_liquidation(
        entry=entry,
        stop=95.0,
        leverage=3,
        side="long",
        fee_pct_per_side=0.1,
        mmr=DEFAULT_MMR,
    )


def test_three_x_long_stop_near_liquidation_region_skipped() -> None:
    entry = 100.0
    liq = estimate_liquidation_price(
        entry=entry, leverage=3, side="long", fee_pct_per_side=0.1, mmr=DEFAULT_MMR
    )
    assert liq is not None
    assert stop_beyond_liquidation(
        entry=entry,
        stop=liq,
        leverage=3,
        side="long",
        fee_pct_per_side=0.1,
        mmr=DEFAULT_MMR,
    )


def test_ten_x_stop_past_liq_skipped() -> None:
    entry = 100.0
    liq = estimate_liquidation_price(
        entry=entry, leverage=10, side="long", fee_pct_per_side=0.1, mmr=DEFAULT_MMR
    )
    assert liq is not None
    assert stop_beyond_liquidation(
        entry=entry,
        stop=liq - 1.0,
        leverage=10,
        side="long",
        fee_pct_per_side=0.1,
        mmr=DEFAULT_MMR,
    )


def test_missing_mmr_uses_default_one_percent() -> None:
    assert resolve_mmr(None) == pytest.approx(0.01)


def test_fees_tighten_liq_toward_entry() -> None:
    low_fee = estimate_liquidation_price(
        entry=100.0, leverage=5, side="long", fee_pct_per_side=0.01, mmr=0.01
    )
    high_fee = estimate_liquidation_price(
        entry=100.0, leverage=5, side="long", fee_pct_per_side=0.2, mmr=0.01
    )
    assert low_fee is not None and high_fee is not None
    assert high_fee > low_fee


def test_spot_and_cross_not_applied() -> None:
    assert not applies_liquidation_guard("spot", "isolated")
    assert not applies_liquidation_guard("usdt_swap", "cross")
    assert not entry_blocked_by_liquidation(
        market_type="spot",
        margin_mode="isolated",
        side="long",
        entry=100.0,
        stop=50.0,
        leverage=10,
        fee_pct_per_side=0.1,
    )


def test_clearance_inside_buffer_skipped() -> None:
    entry = 100.0
    liq = estimate_liquidation_price(
        entry=entry, leverage=3, side="long", fee_pct_per_side=0.1, mmr=DEFAULT_MMR
    )
    assert liq is not None
    clearance = entry * 0.001
    assert stop_beyond_liquidation(
        entry=entry,
        stop=liq + clearance * 0.5,
        leverage=3,
        side="long",
        fee_pct_per_side=0.1,
        mmr=DEFAULT_MMR,
    )


def test_leverage_one_long_normal_stop_allowed() -> None:
    assert not entry_blocked_by_liquidation(
        market_type="usdt_swap",
        margin_mode="isolated",
        side="long",
        entry=100.0,
        stop=90.0,
        leverage=1,
        fee_pct_per_side=0.1,
    )


def test_missing_stop_does_not_block() -> None:
    assert not entry_blocked_by_liquidation(
        market_type="usdt_swap",
        margin_mode="isolated",
        side="long",
        entry=100.0,
        stop=None,
        leverage=3,
        fee_pct_per_side=0.1,
    )
