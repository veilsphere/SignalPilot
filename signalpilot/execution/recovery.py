"""Restart reconcile: local rows vs exchange open orders/positions."""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass, field
from typing import Any

from signalpilot.config import AppConfig
from signalpilot.execution.crash_recovery import recover_crash_before_persist
from signalpilot.execution.guardian import audit_protection, detect_manual_sl_removal
from signalpilot.execution.near_entry import is_stop_or_tp_leg
from signalpilot.storage import db as storage

logger = logging.getLogger(__name__)


@dataclass
class ReconcileReport:
    orphans: list[str] = field(default_factory=list)
    missing_local_orders: list[str] = field(default_factory=list)
    unprotected: list[str] = field(default_factory=list)
    repaired_stops: list[str] = field(default_factory=list)
    alerts: list[str] = field(default_factory=list)


def reconcile_on_startup(
    conn: sqlite3.Connection,
    adapter: Any,
    config: AppConfig,
) -> ReconcileReport:
    """Compare sqlite orders/positions with the adapter; repair unprotected when possible.

    Never blindly re-creates market entries. Orphans are alert-only unless
    ``recovery.adopt_orphans`` is true.
    """
    storage.init_schema(conn)
    report = ReconcileReport()

    adopted = recover_crash_before_persist(conn, adapter)
    if adopted:
        report.alerts.append(f"adopted {len(adopted)} orders after crash-before-persist")

    local_orders = {o["client_order_id"]: o for o in storage.list_open_orders(conn)}
    positions_by_signal = storage.list_positions_by_signal(conn)
    try:
        exchange_orders = adapter.fetch_open_orders()
    except Exception as exc:
        # Some venues (Bitunix) require a symbol — skip broad scan.
        logger.warning("fetch_open_orders during reconcile failed: %s", exc)
        exchange_orders = []

    exchange_by_client: dict[str, dict[str, Any]] = {}
    for order in exchange_orders:
        cid = order.get("clientOrderId") or order.get("clientOid")
        if cid:
            exchange_by_client[str(cid)] = order

    for cid, local in local_orders.items():
        if cid in exchange_by_client:
            continue
        signal_id = str(local.get("signal_id") or "")
        pos = positions_by_signal.get(signal_id)
        pos_closed = (
            pos is None
            or str(pos.get("status") or "").lower() != "open"
            or float(pos.get("qty") or 0) <= 0
        )
        if is_stop_or_tp_leg(local.get("leg")) and pos_closed:
            storage.upsert_order(
                conn,
                client_order_id=cid,
                exchange_order_id=local.get("exchange_order_id"),
                signal_id=local.get("signal_id"),
                leg=local.get("leg"),
                symbol=local.get("symbol"),
                side=local.get("side"),
                status="cancelled",
                qty=local.get("qty"),
                filled=local.get("filled"),
                price=local.get("price"),
            )
            continue
        # Query by client id when the open-order lists did not include this cid.
        try:
            found = adapter.fetch_order(
                str(local.get("exchange_order_id") or ""),
                local.get("symbol"),
                client_order_id=cid,
            )
        except Exception:
            found = None
        if found is None:
            if is_stop_or_tp_leg(local.get("leg")) and pos_closed:
                storage.upsert_order(
                    conn,
                    client_order_id=cid,
                    exchange_order_id=local.get("exchange_order_id"),
                    signal_id=local.get("signal_id"),
                    leg=local.get("leg"),
                    symbol=local.get("symbol"),
                    side=local.get("side"),
                    status="cancelled",
                    qty=local.get("qty"),
                    filled=local.get("filled"),
                    price=local.get("price"),
                )
                continue
            report.missing_local_orders.append(cid)
            report.alerts.append(
                f"local open order {cid} missing on exchange — marked unknown, not recreated"
            )
            storage.upsert_order(
                conn,
                client_order_id=cid,
                exchange_order_id=local.get("exchange_order_id"),
                signal_id=local.get("signal_id"),
                leg=local.get("leg"),
                symbol=local.get("symbol"),
                side=local.get("side"),
                status="unknown",
                qty=local.get("qty"),
                filled=local.get("filled"),
                price=local.get("price"),
            )

    local_positions = storage.list_open_positions(conn)
    local_symbols = {p["symbol"] for p in local_positions}

    # Orphan detection: exchange position without local row (swap/paper).
    for pos in local_positions:
        if not pos.get("has_stop"):
            report.unprotected.append(pos["signal_id"])
            repaired = _repair_unprotected(conn, adapter, config, pos)
            if repaired:
                report.repaired_stops.append(pos["signal_id"])

    # Best-effort orphan scan when adapter exposes fetch_position per local symbol only.
    # Full account position listing is venue-specific; we do not invent endpoints.
    for symbol in local_symbols:
        try:
            remote = adapter.fetch_position(symbol)
        except Exception:
            remote = None
        if remote and not any(p["symbol"] == symbol for p in local_positions):
            report.orphans.append(symbol)
            msg = f"orphan exchange position on {symbol}"
            if not config.recovery.adopt_orphans:
                report.alerts.append(msg + " (not adopted; recovery.adopt_orphans=false)")
            else:
                report.alerts.append(msg + " (adopt requested — manual review still required)")

    detect_manual_sl_removal(conn, adapter)
    audit_protection(conn, adapter=adapter)

    for alert in report.alerts:
        logger.warning("reconcile: %s", alert)
    return report


def _repair_unprotected(
    conn: sqlite3.Connection,
    adapter: Any,
    config: AppConfig,
    pos: dict[str, Any],
) -> bool:
    symbol = pos["symbol"]
    qty = float(pos.get("qty") or 0)
    side = pos.get("side")
    if qty <= 0 or side not in ("long", "short"):
        return False
    # Closing side for a stop.
    stop_side = "sell" if side == "long" else "buy"
    # Prefer last known signal SL from processed raw — not available here; use fallback.
    fallback = config.recovery.fallback_sl_pct
    entry = float(pos.get("entry_price") or 0)
    if fallback is None or entry <= 0:
        if config.exchange.market_type == "usdt_swap":
            logger.error(
                "Unprotected swap position %s — flattening (no fallback_sl_pct)",
                pos["signal_id"],
            )
            try:
                adapter.create_order(
                    symbol,
                    stop_side,
                    "market",
                    qty,
                    reduce_only=True,
                )
            except Exception as exc:
                logger.error("Flatten failed for %s: %s", pos["signal_id"], exc)
                return False
            storage.upsert_position(
                conn,
                signal_id=pos["signal_id"],
                symbol=symbol,
                side=side,
                qty=0.0,
                entry_price=entry,
                status="closed",
                has_stop=False,
            )
            return True
        logger.error("Unprotected spot position %s — alerting only", pos["signal_id"])
        return False

    stop_price = entry * (1.0 - fallback / 100.0) if side == "long" else entry * (
        1.0 + fallback / 100.0
    )
    try:
        adapter.place_protective_stop(symbol, stop_side, qty, stop_price, reduce_only=True)
        storage.upsert_position(
            conn,
            signal_id=pos["signal_id"],
            symbol=symbol,
            side=side,
            qty=qty,
            entry_price=entry,
            status="open",
            has_stop=True,
        )
        return True
    except Exception as exc:
        logger.error("Failed to place recovery stop for %s: %s", pos["signal_id"], exc)
        return False
