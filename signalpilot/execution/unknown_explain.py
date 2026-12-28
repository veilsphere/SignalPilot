"""Build operator-facing explanations for unconfirmed (UNKNOWN) orders."""

from __future__ import annotations

import sqlite3
from typing import Any

from signalpilot.storage import db as storage

_DEFINITE_REJECT_HINTS = (
    "400100",
    "increment invalid",
    "order size increment",
    "exchange_lookup_empty",
    "was not found on the exchange",
    "404",
)


def enrich_unknown_row(conn: sqlite3.Connection, row: dict[str, Any]) -> dict[str, Any]:
    """Attach stored error detail and explanation flags to an orders row."""
    out = dict(row)
    cid = str(row.get("client_order_id") or "")
    detail = storage.latest_order_transition_detail(conn, cid) if cid else None
    filled = float(row.get("filled") or 0.0)
    exchange_id = str(row.get("exchange_order_id") or "").strip()
    detail_l = (detail or "").lower()
    lookup_empty = any(
        hint in detail_l for hint in ("exchange_lookup_empty", "not found on the exchange")
    )
    definite_reject = any(hint in detail_l for hint in _DEFINITE_REJECT_HINTS)
    almost_never_existed = (not exchange_id) and filled == 0.0 and (lookup_empty or definite_reject)
    out.update(
        {
            "stored_detail": detail,
            "filled": filled,
            "has_exchange_id": bool(exchange_id),
            "lookup_empty": lookup_empty,
            "almost_never_existed": almost_never_existed,
        }
    )
    return out


def enrich_unknown_rows(
    conn: sqlite3.Connection, rows: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    return [enrich_unknown_row(conn, row) for row in rows]
