"""Prove size snaps floor (never round up) except explicit min-lot bump."""

from signalpilot.exchange.precision import snap_base_amount


def test_floor_not_nearest_on_partial_lot() -> None:
    snapped = snap_base_amount(1.019, amount_step="0.01", min_amount="0.01")
    assert snapped.ok and snapped.amount == 1.01
