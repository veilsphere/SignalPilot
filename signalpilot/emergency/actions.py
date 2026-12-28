"""Emergency actions: cancel pending entries (L2), authorized reduction (L3)."""

from __future__ import annotations

import logging
import sqlite3
from typing import Any, Literal

from signalpilot.execution.states import OrderState
from signalpilot.execution.transition import transition_order
from signalpilot.storage import db as storage

logger = logging.getLogger(__name__)

PROTECTIVE_LEG_PREFIXES = ("sl", "tp", "stop", "protect")


def _is_protective_leg(leg: str | None) -> bool:
    if not leg:
        return False
    low = leg.lower()
    if low == "sl":
        return True
    return low.startswith("tp") or low.startswith("stop") or low.startswith("protect")


def cancel_pending_entry_orders(
    conn: sqlite3.Connection,
    adapter: Any,
    *,
    dry_run: bool = False,
) -> list[str]:
    """Cancel open entry legs only; never protective SL/TP."""
    cancelled: list[str] = []
    for row in storage.list_open_orders(conn):
        leg = str(row.get("leg") or "")
        if _is_protective_leg(leg):
            continue
        if leg not in ("entry", "") and not leg.startswith("entry"):
            continue
        cid = str(row["client_order_id"])
        if dry_run:
            cancelled.append(cid)
            continue
        try:
            adapter.cancel_order(
                str(row.get("exchange_order_id") or ""),
                row.get("symbol"),
                client_order_id=cid,
            )
            storage.upsert_order(
                conn,
                client_order_id=cid,
                exchange_order_id=row.get("exchange_order_id"),
                signal_id=row.get("signal_id"),
                leg=leg,
                symbol=row.get("symbol"),
                side=row.get("side"),
                status=OrderState.cancelled.value.lower(),
                qty=row.get("qty"),
                filled=row.get("filled"),
                price=row.get("price"),
            )
            transition_order(
                conn,
                client_order_id=cid,
                from_state=row.get("status"),
                to_state=OrderState.cancelled,
                detail="emergency_l2",
            )
            cancelled.append(cid)
            storage.append_risk_audit(conn, action="emergency_l2_cancel", detail=cid)
        except Exception as exc:
            logger.error("emergency L2 cancel failed %s: %s", cid, exc)
            storage.append_risk_audit(
                conn, action="emergency_l2_cancel_failed", detail=f"{cid}:{exc}"
            )
            from signalpilot.exchange.venue_error import parse_from_exception
            from signalpilot.execution.order_audit import record_order_event

            info = parse_from_exception(exc)
            record_order_event(
                conn,
                venue=getattr(adapter, "venue", "exchange"),
                intent="cancel",
                outcome="failure",
                signal_id=row.get("signal_id"),
                symbol=row.get("symbol"),
                side=row.get("side"),
                leg=leg,
                client_order_id=cid,
                venue_code=info.official_code,
                venue_message=info.message,
                request_id=info.request_id,
                http_status=info.http_status,
                detail=info.safe_text,
            )
    return cancelled


def execute_authorized_reduction(
    conn: sqlite3.Connection,
    adapter: Any,
    *,
    reduce_pct: float = 100.0,
    market_type: Literal["spot", "usdt_swap"] = "spot",
) -> list[str]:
    """L3: reduce or close open positions (market), reduce-only on swap."""
    from decimal import Decimal

    closed_signals: list[str] = []
    pct = Decimal(str(reduce_pct)) / Decimal("100")
    for pos in storage.list_open_positions(conn):
        signal_id = str(pos["signal_id"])
        symbol = str(pos["symbol"])
        qty = Decimal(str(pos["qty"] or 0))
        if qty <= 0:
            continue
        side = pos.get("side")
        reduce_qty = float(qty * pct)
        close_side = "sell" if side == "long" else "buy"
        try:
            adapter.create_order(
                symbol,
                close_side,  # type: ignore[arg-type]
                "market",
                reduce_qty,
                reduce_only=market_type == "usdt_swap",
            )
            new_qty = float(max(Decimal(0), qty - Decimal(str(reduce_qty))))
            storage.upsert_position(
                conn,
                signal_id=signal_id,
                symbol=symbol,
                side=side if isinstance(side, str) else None,
                qty=new_qty,
                entry_price=pos.get("entry_price"),
                status="closed" if new_qty <= 0 else "open",
                has_stop=bool(pos.get("has_stop")),
            )
            cleanup_trade_orders(conn, adapter, signal_id=signal_id)
            closed_signals.append(signal_id)
        except Exception as exc:
            logger.error("emergency L3 reduce failed signal=%s: %s", signal_id, exc)
    return closed_signals


def cleanup_trade_orders(conn: sqlite3.Connection, adapter: Any, *, signal_id: str) -> int:
    """Cancel open orders for one signal only (not whole account)."""
    n = 0
    for row in storage.list_open_orders(conn):
        if row.get("signal_id") != signal_id:
            continue
        cid = str(row["client_order_id"])
        try:
            adapter.cancel_order(
                str(row.get("exchange_order_id") or ""),
                row.get("symbol"),
                client_order_id=cid,
                stop=_is_protective_leg(str(row.get("leg") or "")),
            )
            n += 1
        except Exception:
            pass
    return n
