"""Favorable-side near-entry (better price than signal entry within stop bounds)."""

from __future__ import annotations

from signalpilot.execution.near_entry import price_is_near_entry
from signalpilot.signals.models import EntryZone, NormalizedSignal, TakeProfitLevel
from tests.test_near_entry import _sig


def test_short_above_entry_accepted_within_stop() -> None:
    sig = _sig(side="short", entry=0.05675, sl=0.0585)
    ok, reason = price_is_near_entry(sig, 0.0575, max_slippage_pct=0.15)
    assert ok is True and reason is None


def test_short_below_entry_beyond_slippage_rejected() -> None:
    sig = _sig(side="short", entry=100.0, sl=105.0)
    ok, reason = price_is_near_entry(
        sig, 99.8, max_slippage_pct=0.15, max_adverse_r=0.0
    )
    assert ok is False and reason == "price_not_near_entry"


def test_short_at_or_above_stop_rejected() -> None:
    sig = _sig(side="short", entry=100.0, sl=105.0)
    ok, reason = price_is_near_entry(sig, 105.0, max_slippage_pct=5.0)
    assert ok is False and reason == "price_not_near_entry"
    ok, reason = price_is_near_entry(sig, 106.0, max_slippage_pct=5.0)
    assert ok is False and reason == "price_not_near_entry"


def test_long_below_entry_accepted_within_stop() -> None:
    sig = _sig(side="long", entry=100.0, sl=95.0)
    ok, reason = price_is_near_entry(sig, 99.5, max_slippage_pct=0.15)
    assert ok is True and reason is None


def test_long_above_entry_beyond_slippage_rejected() -> None:
    sig = _sig(side="long", entry=100.0, sl=95.0)
    ok, reason = price_is_near_entry(
        sig, 100.3, max_slippage_pct=0.15, max_adverse_r=0.0
    )
    assert ok is False and reason == "price_not_near_entry"


def test_long_at_or_below_stop_rejected() -> None:
    sig = _sig(side="long", entry=100.0, sl=95.0)
    ok, reason = price_is_near_entry(sig, 95.0, max_slippage_pct=5.0)
    assert ok is False and reason == "price_not_near_entry"
    ok, reason = price_is_near_entry(sig, 94.0, max_slippage_pct=5.0)
    assert ok is False and reason == "price_not_near_entry"


def test_short_zone_favorable_outside_band_accepted() -> None:
    sig = _sig(
        side="short",
        entry=100.0,
        sl=108.0,
        tps=[TakeProfitLevel(price=90.0)],
    )
    sig.entry_zone = EntryZone(low=99.0, high=100.0)
    ok, reason = price_is_near_entry(sig, 105.0, max_slippage_pct=0.15)
    assert ok is True and reason is None


def test_short_zone_through_stop_rejected() -> None:
    sig = _sig(side="short", entry=100.0, sl=105.0)
    sig.entry_zone = EntryZone(low=99.0, high=100.0)
    ok, reason = price_is_near_entry(sig, 105.5, max_slippage_pct=0.15)
    assert ok is False and reason == "price_outside_entry_zone"


def test_initial_sl_used_for_favorable_bounds() -> None:
    sig = NormalizedSignal(
        id="s1",
        symbol="BTCUSDT",
        side="short",
        entry=100.0,
        sl=101.0,
        initial_sl=106.0,
        status="open",
    )
    ok, _ = price_is_near_entry(sig, 104.0, max_slippage_pct=0.15)
    assert ok is True
    ok, reason = price_is_near_entry(sig, 106.0, max_slippage_pct=0.15)
    assert ok is False and reason == "price_not_near_entry"