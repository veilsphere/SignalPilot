"""Normalize venue order status for local SQLite rows."""

from __future__ import annotations

_DONE = frozenset({"closed", "filled", "done"})
_GONE = frozenset({"cancelled", "canceled", "rejected", "expired"})


def local_order_status(venue_status: str | None, *, filled: float) -> str:
    """Map exchange status to a local terminal or working status."""
    status = str(venue_status or "").lower()
    if filled <= 0:
        if status in _DONE or status in _GONE:
            return "cancelled"
        return status or "open"
    if status in _DONE:
        return "closed"
    if status in _GONE:
        return "cancelled"
    return status or "open"
