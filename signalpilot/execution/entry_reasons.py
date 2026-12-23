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

# Risk / sizing rejects stay sticky in processed_signals. Reconciler re-entry
# must not hammer the same payload (observed: sig_944025fc0e73, 121 retries).
_RISK_SKIP_REASONS = frozenset(
    {
        "max_portfolio_risk_pct",
        "max_total_open_risk",
        "max_concurrent_positions",
        "max_positions_per_symbol",
        "max_daily_loss",
        "max_drawdown",
        "requires_review",
        "entries_paused",
        "unverified_equity",
        "stale_equity",
        "invalid_equity",
        "below_min_amount",
        "BELOW_MIN_LOT",
        "below_min_lot",
        "min_lot",
        "sizing_reject",
        "unprotected_exposure",
        "missing_protection",
        "stale_price",
        "market_type_mismatch",
        "circuit_breaker_tripped",
    }
)
_RISK_SKIP_PREFIXES = (
    "stop_distance",
    "max_",
    "sizing",
)

MAX_RISK_RECONSIDER_ATTEMPTS = 3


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


def is_risk_or_sizing_skip(reason: str | None) -> bool:
    """True for capital / sizing rejects that must stay sticky by default."""
    text = str(reason or "").strip()
    if not text:
        return False
    if text in _RISK_SKIP_REASONS:
        return True
    lowered = text.lower()
    if lowered in {r.lower() for r in _RISK_SKIP_REASONS}:
        return True
    return any(lowered.startswith(prefix) for prefix in _RISK_SKIP_PREFIXES)


def is_sticky_entry_skip(reason: str | None) -> bool:
    """True when the same payload must not be retried automatically."""
    if not reason:
        return False
    if is_transient_entry_reason(reason):
        return False
    from signalpilot.execution.entry_retry import recheck_policy

    if recheck_policy(reason) is not None:
        return False
    return True
