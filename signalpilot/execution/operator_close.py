"""Operator-initiated flatten/cancel using the same path as API site close."""

from __future__ import annotations

import logging
import sqlite3
from typing import Any

from signalpilot.config import AppConfig, Mode
from signalpilot.exchange.factory import create_adapter
from signalpilot.execution.manager import ExecutionManager, signal_to_ccxt_symbol
from signalpilot.operator_audit import append_operator_audit
from signalpilot.secrets import Secrets, SecretsError, load_secrets
from signalpilot.signals.models import NormalizedSignal
from signalpilot.storage import db as storage

logger = logging.getLogger(__name__)


def _signal_from_open_state(
    conn: sqlite3.Connection, signal_id: str
) -> tuple[NormalizedSignal | None, str | None]:
    """Build a signal stub from an open position or still-open orders."""
    pos = storage.get_position(conn, signal_id)
    open_orders = [
        o for o in storage.list_open_orders(conn) if str(o.get("signal_id") or "") == signal_id
    ]
    if pos is not None and str(pos.get("status") or "") == "open":
        symbol = pos.get("symbol")
        side = pos.get("side") if pos.get("side") in ("long", "short") else None
        entry = pos.get("entry_price")
        return (
            NormalizedSignal(
                id=signal_id,
                symbol=str(symbol) if symbol else None,
                side=side,
                entry=float(entry) if entry is not None else None,
                status="closed",
                raw={"id": signal_id, "status": "closed", "operator_close": True},
            ),
            None,
        )
    if open_orders:
        first = open_orders[0]
        symbol = first.get("symbol")
        raw_side = first.get("side")
        side = None
        if raw_side in ("long", "short"):
            side = raw_side
        elif raw_side == "buy":
            side = "long"
        elif raw_side == "sell":
            side = "short"
        return (
            NormalizedSignal(
                id=signal_id,
                symbol=str(symbol) if symbol else None,
                side=side,
                status="cancelled",
                raw={"id": signal_id, "status": "cancelled", "operator_close": True},
            ),
            None,
        )
    if pos is not None:
        return None, "already_closed"
    return None, "not_found"


def _adapter_for_close(cfg: AppConfig, secrets: Secrets | None) -> tuple[Any, bool]:
    """Return (adapter, owns_adapter). PAPER/BACKTEST/SHADOW never wrap a live venue here."""
    if secrets is None:
        require_exchange = cfg.mode in (Mode.live, Mode.testnet)
        secrets = load_secrets(require_mtb=False, require_exchange=require_exchange)
    adapter = create_adapter(cfg, secrets)
    return adapter, True


def close_open_signal(
    *,
    cfg: AppConfig,
    conn: sqlite3.Connection,
    signal_id: str,
    actor: str,
    source: str,
    adapter: Any | None = None,
    manager: ExecutionManager | None = None,
    secrets: Secrets | None = None,
) -> dict[str, Any]:
    """Cancel outstanding legs and flatten the matching position, if any.

    Uses the same flatten/cancel path as an API or manual site close.
    Does not invent fills or PnL. PAPER/SHADOW/BACKTEST adapters cannot
    place or cancel real live orders.
    """
    storage.init_schema(conn)
    sid = str(signal_id or "").strip()
    if not sid:
        return {"ok": False, "reason": "missing_signal_id"}

    signal, missing = _signal_from_open_state(conn, sid)
    if signal is None:
        append_operator_audit(
            conn,
            action="operator_close",
            category="trading",
            actor=actor,
            source=source,
            detail=sid,
            reason=missing or "not_found",
        )
        return {"ok": False, "reason": missing or "not_found"}

    owns_adapter = False
    local_manager = manager
    try:
        if local_manager is None:
            if adapter is None:
                try:
                    adapter, owns_adapter = _adapter_for_close(cfg, secrets)
                except SecretsError as exc:
                    return {"ok": False, "reason": f"secrets:{exc}"}
                try:
                    adapter.connect()
                except Exception as exc:  # noqa: BLE001
                    logger.exception("operator close: adapter connect failed")
                    return {"ok": False, "reason": f"connect:{exc}"}
            local_manager = ExecutionManager(cfg, adapter, conn)
            from signalpilot.execution.scaled_symbol import venue_signal

            venue_sig = venue_signal(adapter, signal)
            venue = signal_to_ccxt_symbol(venue_sig.symbol) or venue_sig.symbol
            if venue:
                local_manager._symbol_by_signal[sid] = str(venue)
            signal = venue_sig
        else:
            from signalpilot.execution.scaled_symbol import venue_signal

            signal = venue_signal(local_manager, signal)
        result = local_manager.handle_site_close(signal, inferred=False, force=True)
    except Exception as exc:  # noqa: BLE001
        logger.exception("operator close failed signal=%s", sid)
        result = {"ok": False, "reason": str(exc)}
    finally:
        if owns_adapter and adapter is not None:
            try:
                adapter.close()
            except Exception:  # noqa: BLE001
                logger.debug("operator close: adapter close failed", exc_info=True)

    if result.get("ok"):
        storage.mark_signal_locally_closed(conn, sid)
        if local_manager is not None and local_manager.trade_alerts is not None:
            pos = storage.get_position(conn, sid) or {}
            sym = str(
                local_manager._symbol_by_signal.get(sid)
                or pos.get("symbol")
                or signal.symbol
                or ""
            )
            try:
                local_manager._trade_alert_position_closed(
                    sid,
                    sym,
                    pos if pos else {"side": signal.side},
                    reason="operator_close",
                )
            except Exception:  # noqa: BLE001
                logger.warning("operator close trade alert failed signal=%s", sid, exc_info=True)
    reason = result.get("reason")
    append_operator_audit(
        conn,
        action="operator_close",
        category="trading",
        actor=actor,
        source=source,
        detail=f"{sid} {signal.symbol or ''}".strip(),
        reason=None if result.get("ok") else (str(reason) if reason else "close_failed"),
    )
    return result



def _open_trade_ids(conn: sqlite3.Connection) -> list[str]:
    ids: list[str] = []
    seen: set[str] = set()
    for pos in storage.list_open_positions(conn):
        sid = str(pos.get("signal_id") or "")
        if sid and sid not in seen:
            ids.append(sid)
            seen.add(sid)
    for order in storage.list_open_orders(conn):
        leg = str(order.get("leg") or "").lower()
        if not (leg == "entry" or leg.startswith("entry")):
            continue
        sid = str(order.get("signal_id") or "")
        if sid and sid not in seen:
            ids.append(sid)
            seen.add(sid)
    return ids


def stop_all_open_trades(
    *,
    cfg: AppConfig,
    conn: sqlite3.Connection,
    actor: str,
    source: str,
    adapter: Any | None = None,
    manager: ExecutionManager | None = None,
    secrets: Secrets | None = None,
) -> dict[str, Any]:
    """Close every open position and resting entry, then keep new entries blocked
    until the operator explicitly resumes.

    The halt is persisted first so a later poll cannot sneak in a new entry while
    the closes are still running. Protective placement, existing stops, and the
    fill monitor are not affected.
    """
    from signalpilot.execution.entry_halt import REASON_STOP_ALL, halt_new_entries

    storage.init_schema(conn)
    halted = halt_new_entries(
        conn, reason=REASON_STOP_ALL, actor=actor, source=source, detail="stop_all"
    )
    closed: list[str] = []
    failed: list[dict[str, Any]] = []
    for sid in _open_trade_ids(conn):
        result = close_open_signal(
            cfg=cfg,
            conn=conn,
            signal_id=sid,
            actor=actor,
            source=source,
            adapter=adapter,
            manager=manager,
            secrets=secrets,
        )
        if result.get("ok"):
            closed.append(sid)
        else:
            failed.append({"signal_id": sid, "reason": result.get("reason")})
    append_operator_audit(
        conn,
        action="stop_all",
        category="trading",
        actor=actor,
        source=source,
        detail=f"halted={int(halted)} closed={len(closed)} failed={len(failed)}",
        reason=None if halted and not failed else "partial" if closed else "halt_or_close_failed",
    )
    return {
        "ok": bool(halted) and not failed,
        "halted": bool(halted),
        "closed": closed,
        "failed": failed,
    }
