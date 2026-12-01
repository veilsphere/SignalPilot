"""Cancel protective legs locally when their position is flat (no exchange calls)."""

from __future__ import annotations

import sqlite3

from signalpilot.emergency.actions import PROTECTIVE_LEG_PREFIXES
from signalpilot.execution.states import OrderState
from signalpilot.execution.transition import transition_order
from signalpilot.storage import db as storage

_DETAIL = "leftover_position_flat"


def cleanup_leftover_protective_orders(conn: sqlite3.Connection) -> int:
    """Mark protective open orders cancelled when the linked position is missing or flat."""
    cleaned = 0
    for row in storage.list_open_orders(conn):
        leg = str(row.get("leg") or "")
        if not str(leg).lower().startswith(PROTECTIVE_LEG_PREFIXES):
            continue
        signal_id = str(row.get("signal_id") or "")
        if not signal_id:
            continue
        pos = storage.get_position(conn, signal_id)
        qty = float(pos.get("qty") or 0.0) if pos else 0.0
        status = str((pos or {}).get("status") or "").lower()
        if pos and status == "open" and qty > 0:
            continue

        cid = str(row["client_order_id"])
        from_state = str(row.get("status") or "")
        transitioned = transition_order(
            conn,
            client_order_id=cid,
            from_state=from_state,
            to_state=OrderState.cancelled,
            detail=_DETAIL,
        )
        storage.upsert_order(
            conn,
            client_order_id=cid,
            exchange_order_id=row.get("exchange_order_id"),
            signal_id=signal_id,
            leg=leg,
            symbol=row.get("symbol"),
            side=row.get("side"),
            status=OrderState.cancelled.value.lower(),
            qty=row.get("qty"),
            filled=row.get("filled"),
            price=row.get("price"),
        )
        _ = transitioned
        cleaned += 1
    return cleaned