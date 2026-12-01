"""Classify exchange errors that mean the order was never created."""

from __future__ import annotations

import re

_INCREMENT = re.compile(r"increment invalid|order size increment|invalid size increment", re.I)
_KUCOIN_API = re.compile(r"KuCoin API (\d+):")


def is_definite_venue_reject(exc: BaseException | str) -> bool:
    """True when the venue clearly refused the request and created no order."""
    text = str(exc)
    if _INCREMENT.search(text):
        return True
    if "below_min_amount" in text or "below_min_size" in text:
        return True
    match = _KUCOIN_API.search(text)
    if match and match.group(1) != "200000":
        # KuCoin business codes (e.g. 400100 increment, 200004 insufficient balance)
        # mean the order was not accepted. Success is only 200000.
        return True
    return False
