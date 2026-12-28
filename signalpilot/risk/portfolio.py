"""Single-process portfolio exposure (one configured venue; not cross-exchange yet)."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from signalpilot.storage import db as storage


@dataclass(frozen=True)
class VenueExposure:
    venue: str
    open_positions: int
    total_notional_usdt: float
    unprotected: int


def aggregate_exposure(
    conn: sqlite3.Connection,
    *,
    venue: str,
    adapter: Any | None = None,
) -> VenueExposure:
    """Read-only rollup from sqlite; optional adapter balance for equity context."""
    positions = storage.list_open_positions(conn)
    unprot = 0
    total = Decimal("0")
    for p in positions:
        qty = Decimal(str(p.get("qty") or 0.0))
        px = Decimal(str(p.get("entry_price") or 0.0))
        total += qty * px
        if not p.get("has_stop"):
            unprot += 1
    notional = float(total)
    _ = adapter
    return VenueExposure(
        venue=venue,
        open_positions=len(positions),
        total_notional_usdt=notional,
        unprotected=unprot,
    )
