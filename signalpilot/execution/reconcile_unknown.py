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


def _map_exchange_status_to_order_state(status: str) -> OrderState:
    s = status.lower()
    if s in ("open", "new"):
        return OrderState.acknowledged
    if s in ("partially_filled", "partial"):
        return OrderState.partially_filled
    if s in ("closed", "filled"):
        return OrderState.filled
    if s in ("canceled", "cancelled"):
        return OrderState.cancelled
    if s == "rejected":
        return OrderState.rejected
    return OrderState.unknown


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
            exchange_order_id=str(found.get("id"))
            if found.get("id")
            else row.get("exchange_order_id"),
            signal_id=row.get("signal_id"),
            leg=row.get("leg"),
            symbol=sym,
            side=row.get("side"),
            status=new_status,
            qty=row.get("qty"),
            filled=float(found.get("filled") or row.get("filled") or 0),
            price=found.get("average") or row.get("price"),
        )
        mapped = _map_exchange_status_to_order_state(new_status)
        mark_resolved(conn, cid, mapped.value)
        transition_order(
            conn,
            client_order_id=cid,
            from_state=OrderState.unknown.value,
            to_state=mapped,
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


def review_unknown_order(
    conn: sqlite3.Connection, adapter: Any, client_order_id: str
) -> dict[str, Any]:
    """Re-check one UNKNOWN order on the exchange and update the row from the real result.

    Does not invent fills or positions. A confirmed miss (no exchange id, filled=0,
    lookup empty) is recorded as rejected — the order never existed on the venue.
    Fetch errors leave the row UNKNOWN.
    """
    storage.init_schema(conn)
    cid = str(client_order_id or "").strip()
    if not cid:
        return {"ok": False, "reason": "missing_client_order_id"}
    row = storage.get_order_by_client_id(conn, cid)
    if row is None:
        return {"ok": False, "reason": "not_found"}
    status = str(row.get("status") or "").lower()
    if status not in {"unknown"}:
        return {"ok": False, "reason": "not_unknown", "status": status}
    sym = row.get("symbol")
    exchange_id = str(row.get("exchange_order_id") or "")
    try:
        found = adapter.fetch_order(exchange_id, sym, client_order_id=cid)
    except Exception as exc:
        logger.warning("unknown review fetch failed %s: %s", cid, exc)
        return {"ok": False, "reason": "fetch_failed", "error": str(exc)}
    if found is None:
        # "Not found by id" alone is weak evidence (lookup endpoints lag / miss
        # conditional orders). Clearing UNKNOWN re-allows entries, so also require
        # the venue's open-order list for the symbol to not contain it.
        list_open = getattr(adapter, "fetch_open_orders", None)
        try:
            open_now = (list_open(sym) if sym else list_open()) if callable(list_open) else []
        except Exception as exc:  # noqa: BLE001
            logger.warning("unknown review open-orders check failed %s: %s", cid, exc)
            return {"ok": False, "reason": "fetch_failed", "error": str(exc)}
        for o in open_now or []:
            ocid = str(o.get("clientOrderId") or o.get("clientOid") or "")
            oid = str(o.get("id") or "")
            if ocid == cid or (exchange_id and oid == exchange_id):
                return {"ok": False, "reason": "still_open_on_venue"}
        filled = float(row.get("filled") or 0.0)
        storage.upsert_order(
            conn,
            client_order_id=cid,
            exchange_order_id=row.get("exchange_order_id"),
            signal_id=row.get("signal_id"),
            leg=row.get("leg"),
            symbol=sym,
            side=row.get("side"),
            status=OrderState.rejected.value,
            qty=row.get("qty"),
            filled=filled,
            price=row.get("price"),
        )
        mark_resolved(conn, cid, OrderState.rejected.value)
        transition_order(
            conn,
            client_order_id=cid,
            from_state=OrderState.unknown.value,
            to_state=OrderState.rejected,
            detail="exchange_lookup_empty; order was not found on the exchange",
        )
        if count_unresolved_unknown(conn) == 0:
            storage.append_risk_audit(
                conn,
                action="unknown_cleared",
                detail=f"reviewed-not-found={cid}",
            )
        return {
            "ok": True,
            "outcome": "not_on_exchange",
            "status": OrderState.rejected.value,
            "client_order_id": cid,
        }
    new_status = str(found.get("status") or "open")
    filled = float(found.get("filled") or row.get("filled") or 0)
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
        filled=filled,
        price=found.get("average") or row.get("price"),
    )
    mapped = _map_exchange_status_to_order_state(new_status)
    mark_resolved(conn, cid, mapped.value)
    transition_order(
        conn,
        client_order_id=cid,
        from_state=OrderState.unknown.value,
        to_state=mapped,
        detail="review_unknown",
    )
    if count_unresolved_unknown(conn) == 0:
        storage.append_risk_audit(
            conn,
            action="unknown_cleared",
            detail=f"reviewed={cid}",
        )
    return {
        "ok": True,
        "outcome": "updated",
        "status": mapped.value,
        "client_order_id": cid,
        "filled": filled,
        "exchange_order_id": found.get("id"),
    }
