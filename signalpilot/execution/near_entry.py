"""Near-entry checks for open signals (entry zone, else slippage vs entry)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from signalpilot.signals.models import NormalizedSignal

# Ali's 5-minute rule: after this age, enter only if price is still close.
FOLLOW_API_NEAR_ENTRY_GRACE_SECONDS = 300

REASON_OUTSIDE_ZONE = "price_outside_entry_zone"
REASON_NOT_NEAR = "price_not_near_entry"
REASON_NO_REF = "no_entry"
REASON_PRICE_UNAVAILABLE = "entry_price_unavailable"
_AFTER_MAX_AGE = "_after_max_age"


def signal_age_seconds(signal: NormalizedSignal, *, now: datetime | None = None) -> float | None:
    """Age from created_at, or None when the timestamp is missing."""
    created = signal.created_at
    if created is None:
        return None
    current = now or datetime.now(UTC)
    if created.tzinfo is None:
        created = created.replace(tzinfo=UTC)
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)
    return (current - created).total_seconds()


def entry_reference_price(signal: NormalizedSignal) -> float | None:
    if signal.entry is not None:
        try:
            value = float(signal.entry)
        except (TypeError, ValueError):
            value = None
        if value is not None and value > 0:
            return value
    if signal.entries:
        try:
            value = float(signal.entries[0])
        except (TypeError, ValueError, IndexError):
            value = None
        if value is not None and value > 0:
            return value
    return None


def price_is_near_entry(
    signal: NormalizedSignal,
    last: float,
    *,
    max_slippage_pct: float,
) -> tuple[bool, str | None]:
    """True when last is inside the entry zone, or within max_slippage_pct of entry.

    Prefers the signal's entry zone when present. Does not invent a wider band
    than the configured slippage cap.
    """
    try:
        price = float(last)
    except (TypeError, ValueError):
        return False, REASON_PRICE_UNAVAILABLE
    if price <= 0:
        return False, REASON_PRICE_UNAVAILABLE

    zone = signal.entry_zone
    if zone is not None:
        try:
            low, high = float(zone.low), float(zone.high)
        except (TypeError, ValueError):
            return False, REASON_OUTSIDE_ZONE
        if low > high:
            low, high = high, low
        if low <= price <= high:
            return True, None
        return False, REASON_OUTSIDE_ZONE

    ref = entry_reference_price(signal)
    if ref is None:
        return False, REASON_NO_REF
    slip_pct = abs(price - ref) / ref * 100.0
    if slip_pct > float(max_slippage_pct) + 1e-12:
        return False, REASON_NOT_NEAR
    return True, None


def near_entry_skip_reason(
    base_reason: str,
    *,
    age_seconds: float | None,
    grace_seconds: int = FOLLOW_API_NEAR_ENTRY_GRACE_SECONDS,
) -> str:
    """After the grace window, a miss becomes a sticky not-near reason."""
    if age_seconds is not None and age_seconds >= grace_seconds:
        if base_reason.endswith(_AFTER_MAX_AGE):
            return base_reason
        return f"{base_reason}{_AFTER_MAX_AGE}"
    return base_reason


def is_stop_or_tp_leg(leg: Any) -> bool:
    text = str(leg or "").strip().lower()
    if not text:
        return False
    if text in {"sl", "stop", "stop_loss", "stoploss", "tp", "take_profit", "takeprofit"}:
        return True
    if text.startswith("tp") or text.startswith("sl"):
        return True
    return False
