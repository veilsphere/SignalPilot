"""clientOrderId helpers and processed-order tracking in sqlite."""

from __future__ import annotations

import re
import sqlite3
from typing import Any

from signalpilot.storage import db as storage

_SANITIZE = re.compile(r"[^A-Za-z0-9]")


_CLIENT_ID_LEG_RE = re.compile(r"^mtb[a-z0-9]+(entry|reduce|close|sl|tp)\d+", re.IGNORECASE)


def infer_leg_from_client_order_id(client_order_id: str) -> str:
    """Parse leg slug from deterministic clientOrderId (avoids 'sl' in 'entry' false positives)."""
    m = _CLIENT_ID_LEG_RE.match(client_order_id.strip())
    if m:
        return m.group(1).lower()
    return "entry"


def make_client_order_id(signal_id: str, leg: str, n: int = 0, *, max_len: int = 32) -> str:
    """Deterministic slug: mtb{signal_id_short}{leg}{n}, sanitized for venue limits."""
    short = _SANITIZE.sub("", signal_id)[:12]
    leg_s = _SANITIZE.sub("", leg)[:6]
    raw = f"mtb{short}{leg_s}{n}"
    return raw[:max_len]


def next_client_order_id(conn: sqlite3.Connection, signal_id: str, leg: str) -> str:
    """First unused deterministic id for ``leg`` (venues reject a reused clientOid)."""
    n = 0
    while True:
        cid = make_client_order_id(signal_id, leg, n)
        if find_existing(conn, cid) is None:
            return cid
        n += 1


def remember_order(
    conn: sqlite3.Connection,
    *,
    client_order_id: str,
    exchange_order_id: str | None,
    signal_id: str | None,
    leg: str,
    symbol: str | None,
    side: str | None,
    status: str | None,
    qty: float | None,
    filled: float | None = 0.0,
    price: float | None = None,
    qty_decimal: str | None = None,
    price_decimal: str | None = None,
) -> None:
    storage.upsert_order(
        conn,
        client_order_id=client_order_id,
        exchange_order_id=exchange_order_id,
        signal_id=signal_id,
        leg=leg,
        symbol=symbol,
        side=side,
        status=status,
        qty=qty,
        filled=filled,
        price=price,
        qty_decimal=qty_decimal,
        price_decimal=price_decimal,
    )


def find_existing(
    conn: sqlite3.Connection, client_order_id: str
) -> dict[str, Any] | None:
    return storage.get_order_by_client_id(conn, client_order_id)
