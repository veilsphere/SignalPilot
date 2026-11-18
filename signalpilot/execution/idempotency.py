"""clientOrderId helpers and processed-signal tracking.

Phase 0: stub. Phase 2/4 persist mappings in sqlite.
"""

from __future__ import annotations

import re

_SANITIZE = re.compile(r"[^A-Za-z0-9]")


def make_client_order_id(signal_id: str, leg: str, n: int = 0, *, max_len: int = 32) -> str:
    """Deterministic slug: mtb{signal_id_short}{leg}{n}, sanitized for venue limits."""
    short = _SANITIZE.sub("", signal_id)[:12]
    leg_s = _SANITIZE.sub("", leg)[:6]
    raw = f"mtb{short}{leg_s}{n}"
    return raw[:max_len]
