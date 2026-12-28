"""Position Guardian: protection integrity, partial fills, trade-scoped cleanup."""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from signalpilot.emergency.engine import EmergencyLevel
from signalpilot.execution.states import PositionState
from signalpilot.storage import db as storage

logger = logging.getLogger(__name__)

CriticalAlert = Callable[[str], None]


@dataclass
class GuardianReport:
    unprotected: list[str]
    repaired: list[str]
    qty_mismatch: list[str]


def _protected_qty_for_signal(conn: sqlite3.Connection, signal_id: str) -> tuple[float, float]:
    """Open (stop qty, take-profit qty) for one signal.

    They are separate on purpose: a full stop plus full TP ladder is normal and must not
    be summed (that produced a false "protected = 2x position" alarm on every startup).
    """
    sl_total = 0.0
    tp_total = 0.0
    for row in storage.list_open_orders(conn):
        if row.get("signal_id") != signal_id:
            continue
        leg = str(row.get("leg") or "").lower()
        if leg == "sl":
            sl_total += float(row.get("qty") or 0.0)
        elif leg.startswith("tp"):
            tp_total += float(row.get("qty") or 0.0)
    return sl_total, tp_total


def reconcile_fill_vs_protection(
    conn: sqlite3.Connection,
    *,
    signal_id: str,
    position_qty: float,
) -> GuardianReport:
    report = GuardianReport(unprotected=[], repaired=[], qty_mismatch=[])
    sl_qty, tp_qty = _protected_qty_for_signal(conn, signal_id)
    eps = max(1e-9, abs(position_qty) * 1e-6)
    problems: list[str] = []
    if sl_qty > 0 and sl_qty < position_qty - eps:
        problems.append("stop_smaller_than_position")
    # Stops are rounded UP to the lot step, so only a clearly oversized stop
    # (e.g. a stale duplicate) is reported.
    if sl_qty > max(position_qty * 1.5, position_qty + eps):
        problems.append("stop_oversized")
    if tp_qty > position_qty * 1.5 + eps:
        problems.append("take_profits_exceed_position")
    if problems:
        report.qty_mismatch.append(signal_id)
        storage.append_risk_audit(
            conn,
            action="protection_qty_mismatch",
            detail=(
                f"signal={signal_id} pos={position_qty} stop={sl_qty} tps={tp_qty} "
                f"issue={','.join(problems)}"
            ),
        )
    return report


def detect_manual_sl_removal(
    conn: sqlite3.Connection,
    adapter: Any,
    *,
    emergency: Any | None = None,
    alert: CriticalAlert | None = None,
) -> GuardianReport:
    """Mark UNPROTECTED when a local SL row no longer exists open on the exchange."""
    report = GuardianReport(unprotected=[], repaired=[], qty_mismatch=[])
    if not adapter.supports_client_order_id():
        return report
    terminal = frozenset({"canceled", "cancelled", "closed", "rejected", "filled"})
    for order in storage.list_open_orders(conn):
        if str(order.get("leg") or "").lower() != "sl":
            continue
        cid = str(order["client_order_id"])
        sym = order.get("symbol")
        try:
            remote = adapter.fetch_order(
                str(order.get("exchange_order_id") or ""),
                sym,
                client_order_id=cid,
            )
        except Exception as exc:
            # A transient API error is not proof the stop is gone; marking the
            # position UNPROTECTED here raised false emergency alerts. Re-check
            # on the next guardian pass instead.
            logger.warning("guardian: SL lookup failed for %s, will retry: %s", cid, exc)
            continue
        if remote is not None and str(remote.get("status") or "").lower() not in terminal:
            continue
        signal_id = str(order.get("signal_id") or "")
        if not signal_id:
            continue
        pos = storage.get_position(conn, signal_id)
        if pos is None or not pos.get("has_stop"):
            continue
        storage.update_order_status(conn, cid, "canceled")
        storage.upsert_position(
            conn,
            signal_id=signal_id,
            symbol=str(pos["symbol"]),
            side=pos.get("side"),
            qty=float(pos.get("qty") or 0),
            entry_price=pos.get("entry_price"),
            status=PositionState.open.value.lower(),  # protection lives in has_stop
            has_stop=False,
        )
        storage.append_state_transition(
            conn,
            entity_type="position",
            entity_id=signal_id,
            from_state=str(pos.get("status") or PositionState.open.value),
            to_state=PositionState.unprotected.value,
            detail="manual_sl_removed",
        )
        storage.append_risk_audit(conn, action="manual_sl_removed", detail=signal_id)
        report.unprotected.append(signal_id)
        if emergency is not None:
            emergency.trigger(
                EmergencyLevel.level_1,
                reason="manual_sl_removed",
                detail=signal_id,
                trigger_key=f"manual_sl:{signal_id}",
            )
        if alert is not None:
            alert(f"CRITICAL manual SL removal signal={signal_id}")
    return report


def audit_protection(
    conn: sqlite3.Connection,
    *,
    emergency: Any | None = None,
    alert: CriticalAlert | None = None,
    adapter: Any | None = None,
) -> GuardianReport:
    report = GuardianReport(unprotected=[], repaired=[], qty_mismatch=[])
    if adapter is not None:
        ext = detect_manual_sl_removal(conn, adapter, emergency=emergency, alert=alert)
        report.unprotected.extend(ext.unprotected)
    for row in storage.list_open_positions(conn):
        signal_id = str(row["signal_id"])
        has_stop = bool(row.get("has_stop"))
        pos_qty = float(row.get("qty") or 0)
        fill_report = reconcile_fill_vs_protection(conn, signal_id=signal_id, position_qty=pos_qty)
        report.qty_mismatch.extend(fill_report.qty_mismatch)

        if not has_stop:
            report.unprotected.append(signal_id)
            storage.upsert_position(
                conn,
                signal_id=signal_id,
                symbol=str(row["symbol"]),
                side=row.get("side"),
                qty=pos_qty,
                entry_price=row.get("entry_price"),
                status=PositionState.open.value.lower(),
                has_stop=False,
            )
            storage.append_state_transition(
                conn,
                entity_type="position",
                entity_id=signal_id,
                from_state=PositionState.open.value,
                to_state=PositionState.unprotected.value,
                detail="missing_stop",
            )
            if emergency is not None:
                emergency.trigger(
                    EmergencyLevel.level_1,
                    reason="unprotected_position",
                    detail=signal_id,
                    trigger_key=f"unprotected:{signal_id}",
                )
            if alert is not None:
                alert(f"CRITICAL unprotected position signal={signal_id}")
    return report


def repair_stop_if_missing(
    conn: sqlite3.Connection,
    adapter: Any,
    *,
    signal_id: str,
    symbol: str,
    side: str,
    qty: float,
    stop_price: float,
    info: Any | None = None,
) -> bool:
    from signalpilot.execution.idempotency import next_client_order_id, remember_order
    from signalpilot.execution.protective_plan import stop_cover_qty

    close_side = "sell" if side == "long" else "buy"
    pos_qty = qty
    qty = stop_cover_qty(qty, info)  # round UP: the stop must never be smaller than the position
    cid = next_client_order_id(conn, signal_id, "sl")
    try:
        order = adapter.place_protective_stop(
            symbol,
            close_side,  # type: ignore[arg-type]
            qty,
            stop_price,
            client_order_id=cid,
            reduce_only=True,
        )
        # Record the stop so guardian, close and hygiene paths can see and cancel it.
        remember_order(
            conn,
            client_order_id=cid,
            exchange_order_id=str(order.get("id"))
            if isinstance(order, dict) and order.get("id")
            else None,
            signal_id=signal_id,
            leg="sl",
            symbol=symbol,
            side=close_side,
            status=str((order or {}).get("status") or "open")
            if isinstance(order, dict)
            else "open",
            qty=qty,
            price=stop_price,
        )
        pos = storage.get_position(conn, signal_id)
        if pos:
            storage.upsert_position(
                conn,
                signal_id=signal_id,
                symbol=symbol,
                side=side,
                qty=pos_qty,
                entry_price=pos.get("entry_price"),
                status=PositionState.open.value.lower(),
                has_stop=True,
            )
        return True
    except Exception as exc:
        logger.error("guardian repair SL failed %s: %s", signal_id, exc)
        return False
