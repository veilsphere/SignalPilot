"""Classify exchange errors that mean the order was never created."""

from __future__ import annotations

from signalpilot.exchange.venue_error import definite_reject_from_text


def is_definite_venue_reject(exc: BaseException | str) -> bool:
    """True when the venue clearly refused the request and created no order."""
    return definite_reject_from_text(str(exc))
