"""Build Telegram context from sqlite (no secrets)."""

from __future__ import annotations

import sqlite3
from typing import Any

from signalpilot.notify.telegram_control import ManagerExecutionControl
from signalpilot.storage import db as storage


def execution_control_for(manager: object | None) -> ManagerExecutionControl | None:
    if manager is None:
        return None
    return ManagerExecutionControl(manager)  # type: ignore[arg-type]


def context_from_db(conn: sqlite3.Connection, *, mode: str, state: str) -> dict[str, Any]:
    storage.init_schema(conn)
    risk = storage.load_risk_state(conn)
    emerg = storage.load_emergency(conn)
    regime = storage.load_market_regime(conn)
    positions = storage.list_open_positions(conn)
    return {
        "mode": mode,
        "state": state,
        "killed": risk.killed,
        "session_pnl": risk.session_realized_pnl,
        "emergency_level": emerg.level,
        "emergency_reason": emerg.reason,
        "regime": regime.state,
        "open_positions": len(positions),
        "positions": positions,
        "open_orders": len(storage.list_open_orders(conn)),
        "reconciled": True,
        "balance": "n/a",
        "process_state": state,
    }
