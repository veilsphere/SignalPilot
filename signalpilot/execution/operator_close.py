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
            # Seed the symbol map so flatten can find the venue symbol.
            venue = signal_to_ccxt_symbol(signal.symbol) or signal.symbol
            if venue:
                local_manager._symbol_by_signal[sid] = str(venue)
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
