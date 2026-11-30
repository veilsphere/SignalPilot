"""Adopt exchange orders after crash between venue ack and sqlite persist."""

from __future__ import annotations

import logging
import sqlite3
from typing import Any

from signalpilot.execution.idempotency import remember_order
from signalpilot.execution.states import OrderState
from signalpilot.execution.transition import transition_order
from signalpilot.storage import db as storage

logger = logging.getLogger(__name__)


def recover_crash_before_persist(conn: sqlite3.Connection, adapter: Any) -> list[str]:
    """Import orders that exist on the venue but missing locally (SUBMITTING transition)."""
    storage.init_schema(conn)
    if not adapter.supports_client_order_id():
        return []
    adopted: list[str] = []
    cur = conn.execute(
        """
        SELECT entity_id, detail FROM state_transitions
        WHERE entity_type = 'order' AND to_state = ?
        ORDER BY id DESC
        """,
        (OrderState.submitting.value,),
    )
    seen: set[str] = set()
    for row in cur.fetchall():
        cid = str(row["entity_id"])
        if cid in seen:
            continue
        seen.add(cid)
        if storage.get_order_by_client_id(conn, cid) is not None:
            continue
        signal_id = str(row["detail"] or "")
        try:
            found = adapter.fetch_order("", None, client_order_id=cid)
        except Exception as exc:
            logger.debug("crash recovery fetch %s: %s", cid, exc)
            continue
        if not found:
            continue
        leg = "entry"
        if "sl" in cid.lower():
            leg = "sl"
        elif "tp" in cid.lower():
            leg = "tp"
        remember_order(
            conn,
            client_order_id=cid,
            exchange_order_id=str(found.get("id")) if found.get("id") else None,
            signal_id=signal_id or None,
            leg=leg,
            symbol=found.get("symbol"),
            side=found.get("side"),
            status=str(found.get("status") or "open"),
            qty=float(found.get("amount") or found.get("remaining") or 0),
            filled=float(found.get("filled") or 0.0),
            price=found.get("average") or found.get("price"),
        )
        transition_order(
            conn,
            client_order_id=cid,
            from_state=OrderState.submitting.value,
            to_state=OrderState.acknowledged,
            detail="crash_recovery_adopt",
        )
        storage.append_risk_audit(conn, action="crash_recovery_adopt", detail=cid)
        adopted.append(cid)
        logger.info("Adopted exchange order after crash clientOrderId=%s", cid)
    return adopted