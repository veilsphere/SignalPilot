"""Classify exchange errors that mean the order was never created."""

from __future__ import annotations

import re

_DEFINITE_CLIENT_API = re.compile(r"\b(?:KuCoin API |API )?(40\d{4})\b", re.I)
_INCREMENT = re.compile(r"increment invalid|order size increment|invalid size increment", re.I)


def is_definite_venue_reject(exc: BaseException | str) -> bool:
    """True when the venue clearly refused the request and created no order."""
    text = str(exc)
    if _INCREMENT.search(text):
        return True
    if "below_min_amount" in text or "below_min_size" in text:
        return True
    return _DEFINITE_CLIENT_API.search(text) is not None
