"""Classify execution entry failures that must not become permanent skips."""

from __future__ import annotations

from signalpilot.exchange.venue_error import definite_reject_from_text

# These can clear without the signal payload changing. Persisting them as a
# sticky skip would drop a legal retry (e.g. after reconcile or a pause).
_TRANSIENT_REASONS = frozenset(
    {
        "awaiting_reconcile",
        "emergency_block",
        "regime_block",
        "unknown_order_block",
        "unknown_orders_pending_reconcile",
        "missing_market_increment",
        "not_running",
        "price_outside_entry_zone",
        "price_not_near_entry",
        "entry_price_unavailable",
        "insufficient_free_margin",
        "free_margin_unavailable",
    }
)
_TRANSIENT_PREFIXES = (
    "process_",
    "create_order:",
    "leverage:",
    "killed:",
)


def is_transient_entry_reason(reason: str | None) -> bool:
    """True when a failed entry should be retried for the same payload."""
    if not reason:
        return True
    text = str(reason)
    if text == "definite_venue_reject":
        return False
    if text in _TRANSIENT_REASONS:
        return True
    if text.startswith("create_order:"):
        remainder = text[len("create_order:") :]
        if definite_reject_from_text(remainder):
            return False
        return True
    return any(text.startswith(prefix) for prefix in _TRANSIENT_PREFIXES)
