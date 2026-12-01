"""Block new submissions while UNKNOWN orders remain unresolved."""

from __future__ import annotations

import sqlite3

from signalpilot.storage import db as storage


def count_unresolved_unknown(conn: sqlite3.Connection) -> int:
    storage.init_schema(conn)
    n = len(storage.list_orders_with_status(conn, "unknown"))
    n += len(storage.list_orders_with_status(conn, "UNKNOWN"))
    return n


def blocks_new_entry(
    conn: sqlite3.Connection,
    *,
    signal_id: str | None = None,
    freeze_others: bool = True,
) -> tuple[bool, str | None]:
    """Return whether a new entry should wait on unresolved UNKNOWN orders.

    When ``freeze_others`` is false (follow-API mode), only the same signal is
    blocked. A failed or unknown order must not pause the rest of the book.
    """
    rows = storage.list_orders_with_status(conn, "unknown") + storage.list_orders_with_status(
        conn, "UNKNOWN"
    )
    if not rows:
        return False, None
    if signal_id:
        for row in rows:
            if row.get("signal_id") == signal_id:
                return True, "unknown_order_block"
        if not freeze_others:
            return False, None
        return True, "unknown_orders_pending_reconcile"
    if not freeze_others:
        return False, None
    return True, "unknown_orders_pending_reconcile"


def mark_resolved(conn: sqlite3.Connection, client_order_id: str, new_status: str) -> None:
    storage.update_order_status(conn, client_order_id, new_status)
