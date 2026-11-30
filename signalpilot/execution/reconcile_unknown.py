"""Resolve UNKNOWN orders via exchange fetch by clientOrderId."""

from __future__ import annotations

import logging
import sqlite3
from typing import Any

from signalpilot.execution.states import OrderState
from signalpilot.execution.transition import transition_order
from signalpilot.execution.unknown_guard import count_unresolved_unknown, mark_resolved
from signalpilot.storage import db as storage

logger = logging.getLogger(__name__)


def reconcile_unknown_orders(conn: sqlite3.Connection, adapter: Any) -> list[str]:
    """Return client_order_ids resolved from UNKNOWN to a terminal/open state."""
    resolved: list[str] = []
    rows = storage.list_orders_with_status(conn, "unknown") + storage.list_orders_with_status(
        conn, "UNKNOWN"
    )
    if not adapter.supports_client_order_id():
        return resolved
    for row in rows:
        cid = str(row["client_order_id"])
        sym = row.get("symbol")
        try:
            found = adapter.fetch_order("", sym, client_order_id=cid)
        except Exception as exc:
            logger.debug("unknown reconcile fetch failed %s: %s", cid, exc)
            continue
        if found is None:
            continue
        new_status = str(found.get("status") or "open")
        storage.upsert_order(
            conn,
            client_order_id=cid,
            exchange_order_id=str(found.get("id")) if found.get("id") else row.get("exchange_order_id"),
            signal_id=row.get("signal_id"),
            leg=row.get("leg"),
            symbol=sym,
            side=row.get("side"),
            status=new_status,
            qty=row.get("qty"),
            filled=float(found.get("filled") or row.get("filled") or 0),
            price=found.get("average") or row.get("price"),
        )
        mark_resolved(conn, cid, new_status)
        transition_order(
            conn,
            client_order_id=cid,
            from_state=OrderState.unknown.value,
            to_state=OrderState.acknowledged
            if new_status in ("open", "new")
            else OrderState.filled,
            detail="reconcile_unknown",
        )
        resolved.append(cid)
    if resolved and count_unresolved_unknown(conn) == 0:
        storage.append_risk_audit(
            conn,
            action="unknown_cleared",
            detail=f"resolved={','.join(resolved[:8])}",
        )
    return resolved