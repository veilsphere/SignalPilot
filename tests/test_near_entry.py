"""Unit tests for near-entry and the 5-minute follow_api grace rule."""

from __future__ import annotations

from datetime import UTC, datetime

from signalpilot.execution.entry_reasons import is_transient_entry_reason
from signalpilot.execution.near_entry import (
    FOLLOW_API_NEAR_ENTRY_GRACE_SECONDS,
    near_entry_skip_reason,
    price_is_near_entry,
)
from signalpilot.signals.models import EntryZone, NormalizedSignal, TakeProfitLevel


def _sig(**kwargs: object) -> NormalizedSignal:
    base: dict[str, object] = {
        "id": "s1",
        "symbol": "BTCUSDT",
        "side": "long",
        "entry": 100.0,
        "sl": 95.0,
        "tps": [TakeProfitLevel(price=105.0)],
        "status": "open",
        "created_at": datetime(2026, 12, 2, tzinfo=UTC),
    }
    base.update(kwargs)
    return NormalizedSignal(**base)


def test_entry_zone_is_preferred_over_slippage() -> None:
    sig = _sig(entry=100.0)
    sig.entry_zone = EntryZone(low=90.0, high=95.0)
    ok, reason = price_is_near_entry(sig, 100.0, max_slippage_pct=5.0)
    assert ok is False and reason == "price_outside_entry_zone"
    ok, reason = price_is_near_entry(sig, 92.0, max_slippage_pct=0.15)
    assert ok is True and reason is None


def test_slippage_band_uses_configured_cap_only() -> None:
    sig = _sig(entry=100.0)
    ok, reason = price_is_near_entry(
        sig, 100.15, max_slippage_pct=0.15, max_adverse_r=0.0
    )
    assert ok is True
    ok, reason = price_is_near_entry(
        sig, 100.16, max_slippage_pct=0.15, max_adverse_r=0.0
    )
    assert ok is False and reason == "price_not_near_entry"


def test_after_five_minutes_not_near_is_sticky() -> None:
    reason = near_entry_skip_reason(
        "price_not_near_entry",
        age_seconds=FOLLOW_API_NEAR_ENTRY_GRACE_SECONDS,
    )
    assert reason == "price_not_near_entry_after_max_age"
    assert is_transient_entry_reason("price_not_near_entry") is True
    assert is_transient_entry_reason(reason) is False
    early = near_entry_skip_reason("price_not_near_entry", age_seconds=60)
    assert early == "price_not_near_entry"


def test_missing_created_at_stays_retryable() -> None:
    reason = near_entry_skip_reason("price_outside_entry_zone", age_seconds=None)
    assert reason == "price_outside_entry_zone"
    assert is_transient_entry_reason(reason) is True
